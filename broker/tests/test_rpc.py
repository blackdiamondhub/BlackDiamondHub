import base64
import json
import os
from unittest import mock

from bdh_sdk import ha
from django.test import TestCase, override_settings

from broker import grants as g
from broker.models import AppInstall, AuditEntry
from broker.ratelimit import limiter
from broker.tokens import authenticate, token_for

from .base import auth, make_install, reset_broker
from broker.tests.base import save_all


class RpcTestCase(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.app = make_install()

    def call(self, op, payload=None, install=None, token=None, port="8099"):
        headers = {"HTTP_AUTHORIZATION": token if token is not None else auth(install or self.app)}
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload or {}),
                                content_type="application/json", SERVER_PORT=port, **headers)

    def ok(self, op, payload=None, **kw):
        resp = self.call(op, payload, **kw)
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertTrue(body["ok"])
        return body["result"]

    def refused(self, op, payload=None, code="forbidden", status=403, **kw):
        resp = self.call(op, payload, **kw)
        self.assertEqual(resp.status_code, status, resp.content)
        self.assertEqual(resp.json()["error"]["code"], code)
        return resp


class TokenTests(RpcTestCase):
    def test_good_token(self):
        self.assertEqual(self.ok("state.keys", {"app": "cams"}), [])
        self.assertEqual(authenticate(token_for(self.app)), self.app)

    def test_bad_and_missing_tokens(self):
        self.refused("state.keys", {"app": "cams"}, token="Bearer nope")
        self.refused("state.keys", {"app": "cams"}, token="")
        self.refused("state.keys", {"app": "cams"}, token=token_for(self.app))  # no "Bearer"
        self.assertTrue(AuditEntry.objects.filter(app_id="?", allowed=False).exists())

    def test_disabled_app(self):
        self.app.enabled = False
        save_all(self.app)
        self.refused("state.keys", {"app": "cams"})

    def test_a_call_marks_the_app_running(self):
        from broker import lifecycle

        self.addCleanup(lifecycle.reset)
        with mock.patch.object(lifecycle, "managed", return_value=True):
            self.refused("state.keys", {"app": "cams"}, token="Bearer nope")
            self.assertNotIn("cams", lifecycle._running_until)
            self.ok("state.keys", {"app": "cams"})
        self.assertIn("cams", lifecycle._running_until)

    def test_rotated_generation_invalidates_old_token(self):
        old = auth(self.app)
        self.app.generation += 1
        save_all(self.app)
        self.refused("state.keys", {"app": "cams"}, token=old)
        self.ok("state.keys", {"app": "cams"})

    def test_other_apps_token_is_that_app(self):
        other = make_install("weather", upstream="http://127.0.0.1:9202")
        self.refused("state.keys", {"app": "cams"}, install=other)
        self.assertEqual(self.ok("state.keys", {"app": "weather"}, install=other), [])

    def test_get_and_unknown_op_and_bad_body(self):
        resp = self.client.get("/_broker/rpc/state.keys", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.app))
        self.assertEqual(resp.status_code, 405)
        self.refused("nope.nothing", code="unknown_op", status=404)
        resp = self.client.post("/_broker/rpc/state.keys", "[1]", content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.app))
        self.assertEqual(resp.status_code, 400)

    def test_body_cap(self):
        big = {"app": "cams", "key": "k", "value": "x" * (300 * 1024)}
        self.refused("state.set", big, code="too_large", status=413)


class OwnDataTests(RpcTestCase):
    def test_state_round_trip(self):
        self.ok("state.set", {"app": "cams", "key": "k", "value": {"a": 1}})
        self.assertEqual(self.ok("state.get", {"app": "cams", "key": "k"}), {"found": True, "value": {"a": 1}})
        self.assertEqual(self.ok("state.keys", {"app": "cams"}), ["k"])
        self.ok("state.delete", {"app": "cams", "key": "k"})
        self.assertEqual(self.ok("state.get", {"app": "cams", "key": "k"}), {"found": False, "value": None})
        self.assertTrue(AuditEntry.objects.filter(app_id="cams", op="state.set", allowed=True).exists())

    def test_other_apps_data_is_forbidden(self):
        for op, payload in [("state.get", {"app": "weather", "key": "k"}),
                            ("state.set", {"app": "weather", "key": "k", "value": 1}),
                            ("state.delete", {"app": "weather", "key": "k"}),
                            ("state.keys", {"app": "weather"}),
                            ("settings.get", {"app": "weather", "key": "k"}),
                            ("alerts.push", {"app": "weather", "key": "k", "title": "t"}),
                            ("alerts.dismiss", {"app": "weather", "key": "k"})]:
            with self.subTest(op=op):
                self.refused(op, payload)
        self.assertTrue(AuditEntry.objects.filter(app_id="cams", op="state.get", allowed=False).exists())

    def test_settings_get(self):
        with mock.patch("hub_settings.store.lookup", return_value=3) as lookup:
            self.assertEqual(self.ok("settings.get", {"app": "cams", "key": "grid"}), {"found": True, "value": 3})
        lookup.assert_called_once_with("cams", "grid")
        with mock.patch("hub_settings.store.lookup", side_effect=KeyError("grid")):
            self.assertEqual(self.ok("settings.get", {"app": "cams", "key": "grid"}),
                             {"found": False, "value": None})

    def test_settings_get_falls_back_to_site_config(self):
        site = {"cams": {"grid": {"a": 1}}, "weather": {"grid": 4}}
        with mock.patch("hub_settings.store.lookup", side_effect=KeyError("grid")), \
                override_settings(HUB_SITE_APPS=site):
            self.assertEqual(self.ok("settings.get", {"app": "cams", "key": "grid"}),
                             {"found": True, "value": {"a": 1}})
            self.assertEqual(self.ok("settings.get", {"app": "cams", "key": "other"}),
                             {"found": False, "value": None})
            # Never another app's table, and never the hub's environment.
            self.refused("settings.get", {"app": "weather", "key": "grid"})
            with mock.patch.dict(os.environ, {"BDH_CAMS_SECRET": "x"}):
                self.assertEqual(self.ok("settings.get", {"app": "cams", "key": "secret"}),
                                 {"found": False, "value": None})

    def test_any_app_reads_public_hub_settings(self):
        with mock.patch("hub_settings.store.lookup", return_value="imperial") as lookup:
            self.assertEqual(self.ok("settings.get", {"app": "hub", "key": "units"}),
                             {"found": True, "value": "imperial"})
            self.ok("settings.get", {"app": "hub", "key": "location"})
        self.assertEqual([c.args for c in lookup.call_args_list], [("hub", "units"), ("hub", "location")])
        self.refused("settings.get", {"app": "hub", "key": "quick"})
        self.refused("settings.get", {"app": "hub", "key": "home_layout"})


class AlertTests(RpcTestCase):
    def test_push_needs_grant(self):
        self.app.granted_permissions = []
        save_all(self.app)
        self.refused("alerts.push", {"app": "cams", "key": "door", "title": "Door"})

    def test_push_rewrites_paths_onto_hub(self):
        with mock.patch("bdh_sdk.alerts.push") as push:
            self.ok("alerts.push", {"app": "cams", "key": "door", "title": "Door",
                                    "embed_url": "/cameras/popup/front", "sound": "/static/ding.mp3"})
        alert = push.call_args.args[0]
        self.assertEqual(alert.app, "cams")
        self.assertEqual(alert.embed_url, "/apps/cams/_bare/cameras/popup/front")
        self.assertEqual(alert.sound, "/apps/cams/_raw/static/ding.mp3")

    def test_push_keeps_admins_only(self):
        with mock.patch("bdh_sdk.alerts.push") as push:
            self.ok("alerts.push", {"app": "cams", "key": "door", "title": "Door",
                                    "embed_url": "/cameras/popup/front", "admins_only": True})
        self.assertTrue(push.call_args.args[0].admins_only)
        self.refused("alerts.push", {"app": "cams", "key": "door", "title": "Door",
                                     "embed_url": "/cameras/popup/front", "admins_only": "yes"},
                     code="invalid", status=400)

    def test_push_invalid(self):
        self.refused("alerts.push", {"app": "cams", "key": "", "title": "Door"}, code="invalid", status=400)

    def test_text_only_push(self):
        # A headless app (SmartHQ) has no page: the hub draws its message, so
        # nothing is resolved onto the app's origin and the tone is passed as is.
        with mock.patch("bdh_sdk.alerts.push") as push:
            self.ok("alerts.push", {"app": "cams", "key": "done:A1", "title": "Laundry done",
                                    "message": "The laundry cycle has completed.", "tone": "warn", "ttl": 15,
                                    "admins_only": True})
        alert = push.call_args.args[0]
        self.assertEqual((alert.message, alert.tone, alert.embed_url, alert.ttl, alert.admins_only),
                         ("The laundry cycle has completed.", "warn", "", 15, True))
        self.assertNotIn("icon", alert.as_dict())

    def test_text_only_push_still_needs_grant_and_own_app(self):
        body = {"app": "cams", "key": "k", "title": "t", "message": "m"}
        with mock.patch("bdh_sdk.alerts.push") as push:
            self.refused("alerts.push", {**body, "app": "weather"})
            self.app.granted_permissions = []
            save_all(self.app)
            self.refused("alerts.push", body)
        push.assert_not_called()

    @mock.patch.object(limiter, "allow", return_value=True)
    def test_text_only_push_refuses_bad_shapes(self, _allow):
        base = {"app": "cams", "key": "k", "title": "t"}
        bad = [
            {"message": "m", "embed_url": "/cameras/popup/front"},     # exactly one content source
            {"message": "m", "tone": "danger"},                        # tone from a fixed set
            {"message": "m", "tone": "<b>"},
            {"message": "x" * 401},                                    # the SDK's MAX_MESSAGE
            {"message": ["m"]},
            {"message": "m", "ttl": 0},
        ]
        with mock.patch("bdh_sdk.alerts.push") as push:
            for extra in bad:
                with self.subTest(extra=str(extra)[:60]):
                    self.refused("alerts.push", {**base, **extra}, code="invalid", status=400)
            push.assert_not_called()
            self.ok("alerts.push", {**base, "message": "x" * 400})
        self.assertEqual(len(push.call_args.args[0].message), 400)

    @mock.patch.object(limiter, "allow", return_value=True)
    def test_push_refuses_paths_out_of_the_app(self, _allow):
        from .test_paths import HOSTILE

        with mock.patch("bdh_sdk.alerts.push") as push:
            for path in [p for p in HOSTILE if not isinstance(p, bytes)]:
                with self.subTest(path=path):
                    self.refused("alerts.push", {"app": "cams", "key": "door", "title": "Door", "embed_url": path},
                                 code="invalid", status=400)
            for sound in ("/../settings/x.mp3", "/%2e%2e/x.mp3", "//evil/x.mp3"):
                self.refused("alerts.push", {"app": "cams", "key": "door", "title": "Door",
                                             "embed_url": "/x/", "sound": sound}, code="invalid", status=400)
        push.assert_not_called()

    def test_dismiss(self):
        with mock.patch("bdh_sdk.alerts.dismiss") as dismiss:
            self.ok("alerts.dismiss", {"app": "cams", "key": "door"})
        dismiss.assert_called_once_with("cams", "door")


class HomeAssistantTests(RpcTestCase):
    def test_read_glob(self):
        with mock.patch("bdh_sdk.ha.get_entity_state", return_value={"state": "3"}) as get:
            self.assertEqual(self.ok("ha.get_entity_state", {"entity_id": "sensor.temp"}), {"state": "3"})
            self.refused("ha.get_entity_state", {"entity_id": "lock.front_door"})
        get.assert_called_once_with("sensor.temp", instance=None)
        with mock.patch("bdh_sdk.ha.get_entity_states", return_value={}) as many:
            self.refused("ha.get_entity_states", {"entity_ids": ["sensor.a", "lock.b"]})
            self.ok("ha.get_entity_states", {"entity_ids": ["sensor.a"]})
        many.assert_called_once_with(["sensor.a"], instance=None)

    def test_instance_passthrough(self):
        from hub_settings import ha as instances
        from hub_settings.models import HAInstance

        self.addCleanup(instances.clear)
        HAInstance.objects.create(id="home", name="Home", url="http://a:8123", is_default=True)
        HAInstance.objects.create(id="cabin", name="Cabin", site="Sun Peaks", url="http://b:8123", order=1)
        self.assertEqual(self.ok("ha.instances"), [
            {"id": "home", "name": "Home", "site": "", "default": True},
            {"id": "cabin", "name": "Cabin", "site": "Sun Peaks", "default": False},
        ])
        with mock.patch("bdh_sdk.ha.get_entity_state", return_value={"state": "1"}) as get:
            self.ok("ha.get_entity_state", {"entity_id": "sensor.a", "instance": "cabin"})
            self.refused("ha.get_entity_state", {"entity_id": "sensor.a", "instance": "nope"},
                         code="invalid", status=400)
            self.refused("ha.get_entity_state", {"entity_id": "sensor.a", "instance": 3},
                         code="invalid", status=400)
        get.assert_called_once_with("sensor.a", instance="cabin")

    def test_instances_needs_a_read_grant(self):
        self.app.granted_permissions = ["alerts"]
        save_all(self.app)
        self.refused("ha.instances")

    def test_all_states_filtered(self):
        states = [{"entity_id": "sensor.a"}, {"entity_id": "lock.b"}, {"entity_id": "sensor.c"}]
        with mock.patch("bdh_sdk.ha.get_all_states", return_value=states):
            got = self.ok("ha.get_all_states")
        self.assertEqual([s["entity_id"] for s in got], ["sensor.a", "sensor.c"])
        self.app.granted_permissions = ["alerts"]
        save_all(self.app)
        self.refused("ha.get_all_states")

    def test_history_is_json(self):
        from datetime import datetime, timezone

        when = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
        with mock.patch("bdh_sdk.ha.get_history", return_value={"sensor.a": [(when, 1.5)]}) as hist:
            got = self.ok("ha.get_history", {"entity_ids": ["sensor.a"], "start": "2026-01-01T00:00:00+00:00"})
        self.assertEqual(got, {"sensor.a": [["2026-01-02T03:04:00+00:00", 1.5]]})
        self.assertIsNone(hist.call_args.args[2])
        self.refused("ha.get_history", {"entity_ids": ["sensor.a"], "start": "yesterday"},
                     code="invalid", status=400)

    def test_call_service_matching(self):
        with mock.patch("bdh_sdk.ha.call_service", return_value=(True, None)) as call:
            self.assertEqual(self.ok("ha.call_service", {"domain": "light", "service": "turn_on",
                                                         "entity_id": "light.x"}), [True, None])
            self.refused("ha.call_service", {"domain": "light", "service": "turn_off"})
            self.refused("ha.call_service", {"domain": "lock", "service": "unlock"})
        call.assert_called_once_with("light", "turn_on", "light.x", None, instance=None)
        self.assertTrue(AuditEntry.objects.filter(op="ha.call_service", allowed=True).exists())
        self.assertTrue(AuditEntry.objects.filter(op="ha.call_service", allowed=False).exists())

    def test_ha_error(self):
        with mock.patch("bdh_sdk.ha.get_entity_state", side_effect=ha.HAError("down")):
            self.refused("ha.get_entity_state", {"entity_id": "sensor.a"}, code="ha_error", status=500)

    def test_media_ops_need_media(self):
        self.refused("ha.upload_media", {"folder": "x", "filename": "a.jpg",
                                         "data": base64.b64encode(b"x").decode(), "content_type": "image/jpeg"})
        self.refused("ha.get_static", {"path": "/local/x.png"})
        self.refused("ha.get_tts", {"engine_id": "tts.x", "message": "hi"})
        self.app.granted_permissions = self.app.requested_permissions = ["media", "ha.read:camera.door"]
        save_all(self.app)
        own = "/api/image_proxy/camera.door?token=abc"
        with mock.patch("bdh_sdk.ha.get_static", return_value=b"png") as static:
            self.assertEqual(self.ok("ha.get_static", {"path": own}), base64.b64encode(b"png").decode())
            self.refused("ha.get_static", {"path": "http://evil/"}, code="forbidden", status=403)
            # Not this app's own media folder (or a proxy for an entity it reads).
            # Only pictures of entities it reads: no media files (not even its
            # own: HA needs a token for those), no TTS cache, nothing else.
            for path in ("/local/x.png", "/media/local/bdh/apps/other/x.png", "/api/tts_proxy/abc.mp3",
                         "/media/local/bdh/apps/cams/x.png", "/media/local/bdh/apps/cams/../other/x.png",
                         "/api/image_proxy/camera.garage?token=abc", "/api/image_proxy/camera.door/../x"):
                self.refused("ha.get_static", {"path": path}, code="forbidden", status=403)
            self.refused("ha.get_static", {"path": own, "instance": "other"}, code="invalid", status=400)
        static.assert_called_once()
        with mock.patch("bdh_sdk.ha.upload_media", return_value="media-source://x") as up:
            self.ok("ha.upload_media", {"folder": "snaps", "filename": "a.jpg",
                                        "data": base64.b64encode(b"x").decode(), "content_type": "image/jpeg"})
            self.refused("ha.upload_media", {"folder": "../etc", "filename": "a.jpg", "data": "eA==",
                                             "content_type": "x"}, code="invalid", status=400)
            self.refused("ha.upload_media", {"folder": "snaps", "filename": "a.sh", "data": "eA==",
                                             "content_type": "x"}, code="invalid", status=400)
        # Always under the app's own namespace, whatever folder it names.
        self.assertEqual(up.call_args.args[0], "bdh/apps/cams/snaps")
        self.assertEqual(up.call_args.args[2], b"x")

    def test_no_raw_websocket_for_apps(self):
        """Apps can't send raw Home Assistant WebSocket commands (they could
        call any service on anything)."""
        self.app.granted_permissions = self.app.requested_permissions = ["ha.ws", "ha.call:light.*"]
        save_all(self.app)
        with mock.patch("bdh_sdk.ha.ws_commands") as ws:
            self.refused("ha.ws_commands", {"messages": [{"type": "get_config"}]},
                         code="unknown_op", status=404)
        ws.assert_not_called()

    def test_registry_needs_a_read_grant(self):
        self.app.granted_permissions = self.app.requested_permissions = ["alerts"]
        save_all(self.app)
        with mock.patch("bdh_sdk.ha.get_registry") as reg:
            self.refused("ha.registry")
        reg.assert_not_called()

    REGISTRY = {
        "entities": [
            {"entity_id": "sensor.fp_temp", "device_id": "d1", "platform": "napoleon"},
            {"entity_id": "lock.front", "device_id": "d2", "platform": "napoleon"},
            {"entity_id": "sensor.hue", "device_id": "d3", "platform": "hue"},
            {"entity_id": "sensor.loose", "device_id": None, "platform": "napoleon"},
        ],
        "devices": [{"id": "d1", "name": "FP"}, {"id": "d2", "name": "Lock"},
                    {"id": "d3", "name": "Bridge"}, {"id": "d4", "name": "Unused"}],
        "unit_system": {"temperature": "°F"},
    }

    def test_registry_filtered_by_read_globs(self):
        with mock.patch("bdh_sdk.ha.get_registry", return_value=self.REGISTRY) as reg:
            got = self.ok("ha.registry")
        reg.assert_called_once_with(platform=None, instance=None)
        self.assertEqual([e["entity_id"] for e in got["entities"]],
                         ["sensor.fp_temp", "sensor.hue", "sensor.loose"])
        self.assertEqual([d["id"] for d in got["devices"]], ["d1", "d3"])
        self.assertEqual(got["unit_system"], {"temperature": "°F"})
        self.assertEqual(got["areas"], [])

    def test_registry_keeps_areas_of_readable_entities_and_devices(self):
        reg = {
            "entities": [{"entity_id": "sensor.fp_temp", "device_id": "d1", "area_id": "den"},
                         {"entity_id": "lock.front", "device_id": "d2", "area_id": "hall"}],
            "devices": [{"id": "d1", "area_id": "lounge"}, {"id": "d2", "area_id": "porch"}],
            "areas": [{"area_id": a, "name": a.title()} for a in ("den", "hall", "lounge", "porch")],
        }
        with mock.patch("bdh_sdk.ha.get_registry", return_value=reg):
            got = self.ok("ha.registry")
        self.assertEqual([a["area_id"] for a in got["areas"]], ["den", "lounge"])

    def test_registry_platform_filter(self):
        with mock.patch("bdh_sdk.ha.get_registry", return_value=self.REGISTRY) as reg:
            got = self.ok("ha.registry", {"platform": "napoleon"})
            self.refused("ha.registry", {"platform": 3}, code="invalid", status=400)
        reg.assert_called_once_with(platform="napoleon", instance=None)
        self.assertEqual([e["entity_id"] for e in got["entities"]], ["sensor.fp_temp", "sensor.loose"])
        self.assertEqual(got["devices"], [{"id": "d1", "name": "FP"}])

    def test_registry_ha_error(self):
        with mock.patch("bdh_sdk.ha.get_registry", side_effect=ha.HAError("down")):
            self.refused("ha.registry", code="ha_error", status=500)

    def test_grant_must_also_be_requested(self):
        self.app.granted_permissions = ["ha.read:*"]
        save_all(self.app)
        self.refused("ha.get_entity_state", {"entity_id": "sensor.a"})


class SpeakerTests(RpcTestCase):
    def test_speakers_need_grant(self):
        self.refused("speakers.list")
        self.refused("speakers.announce", {"message": "hi", "speakers": ["a"]})
        self.app.granted_permissions = self.app.requested_permissions = ["speakers"]
        save_all(self.app)
        with mock.patch("bdh_sdk.speakers.list_speakers", return_value=[("a", "Kitchen")]):
            self.assertEqual(self.ok("speakers.list"), [["a", "Kitchen"]])
        with mock.patch("bdh_sdk.speakers.announce", return_value=[]) as announce:
            self.assertEqual(self.ok("speakers.announce", {"message": "hi", "speakers": ["a"], "volume": 0.5}), [])
        self.assertEqual(announce.call_args.args[:3], ("hi", ["a"], 0.5))

    def grant(self):
        self.app.granted_permissions = self.app.requested_permissions = ["speakers"]
        save_all(self.app)

    def test_devices_and_announce_detail(self):
        self.refused("speakers.devices")
        self.grant()
        dev = {"id": "sonos:R", "legacy_id": "media_player.k", "name": "K", "kind": "sonos",
               "caps": {"audio": True, "duck": True, "text": False, "volume": True}, "online": True}
        with mock.patch("bdh_sdk.speakers.devices", return_value=[dev]):
            self.assertEqual(self.ok("speakers.devices"), [dev])
        with mock.patch("bdh_sdk.speakers.announce", return_value={"a": "played"}) as announce:
            self.assertEqual(self.ok("speakers.announce", {"message": "hi", "speakers": ["a"], "detail": True}),
                             {"a": "played"})
        self.assertIs(announce.call_args.kwargs["detail"], True)

    @mock.patch.object(limiter, "allow", return_value=True)
    def test_announce_message_limit(self, _allow):
        self.grant()
        with mock.patch("bdh_sdk.speakers._backend") as backend:
            backend.announce.return_value = []
            self.assertEqual(self.ok("speakers.announce", {"message": "x" * 200, "speakers": ["a"]}), [])
            backend.announce.reset_mock()
            resp = self.refused("speakers.announce", {"message": "x" * 201, "speakers": ["a"]}, code="invalid", status=400)
        backend.announce.assert_not_called()
        self.assertIn("at most 200 characters", resp.json()["error"]["message"])

    @mock.patch.object(limiter, "allow", return_value=True)
    def test_announce_respect_quiet_hours(self, _allow):
        self.grant()
        with mock.patch("bdh_sdk.speakers._backend") as backend:
            backend.announce.return_value = "quiet"
            self.assertEqual(self.ok("speakers.announce", {"message": "hi", "speakers": ["a"],
                                                           "respect_quiet_hours": True}), "quiet")
            self.assertIs(backend.announce.call_args.kwargs["respect_quiet_hours"], True)
            backend.announce.reset_mock()
            backend.announce.return_value = []
            self.assertEqual(self.ok("speakers.announce", {"message": "hi", "speakers": ["a"]}), [])
            self.assertNotIn("respect_quiet_hours", backend.announce.call_args.kwargs)
            backend.announce.reset_mock()
            for bad in ("yes", 1, None):
                with self.subTest(bad=bad):
                    self.refused("speakers.announce", {"message": "hi", "speakers": ["a"],
                                                       "respect_quiet_hours": bad}, code="invalid", status=400)
            backend.announce.assert_not_called()

    def test_play(self):
        allow = mock.patch.object(limiter, "allow", return_value=True)  # SLOW allows only 3 in a burst
        allow.start()
        self.addCleanup(allow.stop)
        audio = b"ID3" + bytes(300 * 1024)  # over the 256 KB op body limit, under the upload one
        payload = {"audio": base64.b64encode(audio).decode(), "speakers": ["a"], "volume": 30}
        self.refused("speakers.play", payload)
        self.grant()
        with mock.patch("bdh_sdk.speakers.play", return_value=[]) as play:
            self.assertEqual(self.ok("speakers.play", payload), [])
            self.assertEqual(self.ok("speakers.play", {**payload, "night": True, "detail": True}), {})
            self.refused("speakers.play", {**payload, "audio": "not base64!"}, code="invalid", status=400)
            self.refused("speakers.play", {**payload, "speakers": "a"}, code="invalid", status=400)
            self.refused("speakers.play", {**payload, "volume": "loud"}, code="invalid", status=400)
            big = base64.b64encode(bytes(2 * 1024 * 1024 + 1)).decode()
            self.refused("speakers.play", {**payload, "audio": big}, code="too_large", status=413)
        self.assertEqual(play.call_args_list[0].args, (audio, ["a"], 30))
        self.assertEqual(play.call_args_list[0].kwargs, {"night": False, "detail": False})
        self.assertEqual(play.call_args_list[1].kwargs, {"night": True, "detail": True})
        with mock.patch("bdh_sdk.speakers.play", side_effect=ValueError("audio must be an MP3 or WAV")):
            self.refused("speakers.play", payload, code="invalid", status=400)
        entry = AuditEntry.objects.filter(op="speakers.play", allowed=True).latest("id")
        self.assertNotIn(payload["audio"][:40], entry.detail)


class DisplaysStatusTests(RpcTestCase):
    def test_needs_grant_and_leaks_no_page_details(self):
        from datetime import timedelta

        from django.utils import timezone

        from display.models import Heartbeat

        Heartbeat.objects.create(ip="192.168.1.99", last_seen=timezone.now() - timedelta(seconds=90),
                                 path="/secret/page?token=x", user_agent="Mozilla/5.0 X11")
        self.refused("displays.status")
        self.app.granted_permissions = self.app.requested_permissions = [g.DISPLAYS_READ]
        save_all(self.app)
        result = self.ok("displays.status")
        self.assertEqual(set(result), {"ready_since", "now", "clients", "screens"})
        self.assertEqual(result["screens"], [])
        [client] = result["clients"]
        self.assertEqual(set(client), {"ip", "last_seen", "age_seconds"})
        self.assertEqual(client["ip"], "192.168.1.99")
        self.assertGreaterEqual(client["age_seconds"], 90)
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("Mozilla", json.dumps(result))
        self.assertLessEqual(result["ready_since"], result["now"])

    def test_screens_carry_only_signed_samples_by_screen_id(self):
        from datetime import timedelta

        from django.utils import timezone

        from wallscreens import render
        from wallscreens.models import RenderSample, RenderState, WallScreen
        from wallscreens.tests.test_render import sample

        quiet = WallScreen.objects.create(name="Hall", secret_hash="0" * 64, last_ip="192.168.1.98")
        wall = WallScreen.objects.create(name="Kitchen", secret_hash="0" * 64, last_ip="192.168.1.99")
        now = timezone.now()
        for seq in (1, 2):
            RenderSample.objects.create(screen=wall, boot_id=sample()["boot_id"], seq=seq, received_at=now,
                                        observed_at=now - timedelta(seconds=seq), eligible=seq == 2,
                                        data=sample(seq=seq, fault_lines=seq))
        RenderState.objects.create(screen=wall, boot_id=sample()["boot_id"], last_seq=2)
        self.app.granted_permissions = self.app.requested_permissions = [g.DISPLAYS_READ]
        save_all(self.app)
        result = self.ok("displays.status")
        by_name = {s["name"]: s for s in result["screens"]}
        self.assertEqual(set(by_name), {"Hall", "Kitchen"})
        self.assertIsNone(by_name["Hall"]["render"])
        self.assertEqual(by_name["Hall"]["id"], quiet.public_id)
        kitchen = by_name["Kitchen"]
        self.assertEqual(kitchen["id"], wall.public_id)
        self.assertEqual(set(kitchen), {"id", "name", "render"})  # no IP: apps bind by screen id
        self.assertEqual(set(kitchen["render"]), {"observed_at", "received_at", "eligible", "data"})
        self.assertIs(kitchen["render"]["eligible"], True)
        self.assertEqual(set(kitchen["render"]["data"]), set(render.SCHEMA))
        self.assertEqual(kitchen["render"]["data"]["seq"], 2)
        self.assertNotIn("192.168.1.99", json.dumps(result["screens"]))


class StaysCurrentTests(RpcTestCase):
    def test_needs_grant_and_returns_stay_with_identity_key(self):
        from datetime import datetime, timedelta, timezone

        from django.test import RequestFactory

        from hub.context_processors import stay_key

        mt = timezone(timedelta(hours=-7))
        stay = {"guest": "The Smiths", "arrival": datetime(2027, 1, 4, 16, tzinfo=mt),
                "checkout": datetime(2027, 1, 8, 11, tzinfo=mt), "admin": False}
        with mock.patch("hub.status.current_stay", return_value=stay) as cur:
            self.refused("stays.current")
            cur.assert_not_called()
            self.app.granted_permissions = self.app.requested_permissions = [g.STAYS_READ]
            save_all(self.app)
            result = self.ok("stays.current")
            page_key = stay_key(RequestFactory().get("/"))["hub_stay_key"]()
        self.assertEqual(result, {"stay": {
            "guest": "The Smiths", "arrival": "2027-01-04T16:00:00-07:00",
            "checkout": "2027-01-08T11:00:00-07:00", "admin": False, "key": page_key}})
        self.assertEqual(len(page_key), 12)

    def test_stay_key_follows_the_stay_id_through_edits(self):
        from datetime import datetime, timedelta, timezone

        from bdh_sdk import stays

        mt = timezone(timedelta(hours=-7))
        self.app.granted_permissions = self.app.requested_permissions = [g.STAYS_READ]
        save_all(self.app)
        keys = []
        for guest, day in (("The Smiths", 4), ("The Smith family", 5)):
            stay = {"guest": guest, "arrival": datetime(2027, 1, day, 16, tzinfo=mt),
                    "checkout": datetime(2027, 1, 8, 11, tzinfo=mt), "admin": False,
                    "id": "0b6f3c2e-7d1a-4f5e-9c8b-1a2b3c4d5e6f"}
            with mock.patch("hub.status.current_stay", return_value=stay):
                result = self.ok("stays.current")["stay"]
            self.assertNotIn("id", result)  # apps get the key, not the stay's id
            keys.append(result["key"])
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(keys[0], stays.key("", None, "0b6f3c2e-7d1a-4f5e-9c8b-1a2b3c4d5e6f"))

    def test_no_stay(self):
        self.app.granted_permissions = self.app.requested_permissions = [g.STAYS_READ]
        save_all(self.app)
        with mock.patch("hub.status.current_stay", return_value=None):
            self.assertEqual(self.ok("stays.current"), {"stay": None})
        household = {"guest": "Household", "arrival": None, "checkout": None, "admin": True}
        with mock.patch("hub.status.current_stay", return_value=household):
            stay = self.ok("stays.current")["stay"]
        self.assertEqual((stay["arrival"], stay["checkout"], stay["admin"]), (None, None, True))
        self.assertEqual(set(stay), {"guest", "arrival", "checkout", "admin", "key"})


class AssistantSwitchOpTests(RpcTestCase):
    def test_any_app_reads_the_switch(self):
        self.assertEqual(self.ok("assistant.status"),
                         {"enabled": True, "changed_at": None, "source": "", "reason": ""})

    def test_setting_needs_the_permission(self):
        from hub_settings import assistant_switch

        self.refused("assistant.set", {"enabled": False})
        self.assertTrue(assistant_switch.enabled())
        self.assertTrue(AuditEntry.objects.filter(op="assistant.set", allowed=False).exists())

    def test_an_app_with_the_permission_switches_it(self):
        from hub_settings import assistant_switch

        self.app.granted_permissions = self.app.requested_permissions = [g.ASSISTANT_CONTROL]
        save_all(self.app)
        got = self.ok("assistant.set", {"enabled": False, "reason": "x" * 500})
        self.assertFalse(got["enabled"])
        self.assertEqual(got["source"], f"app:{self.app.app_id}")
        self.assertEqual(len(got["reason"]), 120)
        self.assertFalse(assistant_switch.enabled())
        self.assertFalse(self.ok("assistant.status")["enabled"])
        self.assertTrue(AuditEntry.objects.filter(op="assistant.set", allowed=True).exists())
        self.assertTrue(self.ok("assistant.set", {"enabled": True})["enabled"])

    def test_bad_payload(self):
        self.app.granted_permissions = self.app.requested_permissions = [g.ASSISTANT_CONTROL]
        save_all(self.app)
        for bad in ({}, {"enabled": "false"}, {"enabled": 0}, {"enabled": False, "reason": 3}):
            self.refused("assistant.set", bad, code="invalid", status=400)


class LifecycleOpTests(RpcTestCase):
    """An app sets holds and wakes for itself only, through the supervisor."""

    SUPERVISOR = {"BDH_SUPERVISOR_SOCKET": "/run/test.sock", "BDH_SUPERVISOR_TOKEN": "t" * 64}

    def setUp(self):
        super().setUp()
        import httpx

        from broker import supervisor

        self.app.runtime = AppInstall.CONTAINER
        save_all(self.app)
        self.requests, self.reply = [], None
        self.holds, self.wakes = {}, {}

        def serve(request):
            self.requests.append((request.method, request.url.path,
                                  json.loads(request.content) if request.content else None))
            if self.reply:
                return self.reply
            _, _, app_id, kind, key = request.url.path.split("/")
            table = self.holds if kind == "holds" else self.wakes
            if request.method == "PUT":
                table[key] = json.loads(request.content)
            else:
                table.pop(key, None)
            return httpx.Response(200, json={"app_id": app_id, "holds": self.holds, "wakes": self.wakes})

        patcher = mock.patch.object(supervisor, "transport", httpx.MockTransport(serve))
        patcher.start()
        self.addCleanup(patcher.stop)
        settings = override_settings(**self.SUPERVISOR)
        settings.enable()
        self.addCleanup(settings.disable)

    def test_hold_and_release_are_scoped_to_the_caller(self):
        got = self.ok("lifecycle.hold", {"key": "timer:1", "until": "2030-01-01T00:00:00+00:00",
                                         "reason": "r" * 500, "app": "someone-else"})
        self.assertTrue(got["supervised"])
        self.assertEqual(got["holds"]["timer:1"], {"until": 1893456000.0, "reason": "r" * 120})
        self.assertEqual(self.requests[-1][:2], ("PUT", f"/apps/{self.app.app_id}/holds/timer:1"))
        self.ok("lifecycle.release", {"key": "timer:1"})
        self.assertEqual(self.requests[-1][:2], ("DELETE", f"/apps/{self.app.app_id}/holds/timer:1"))
        self.assertTrue(AuditEntry.objects.filter(op="lifecycle.hold", allowed=True).exists())

    def test_wake_and_cancel(self):
        got = self.ok("lifecycle.wake_at", {"key": "flight:AC1", "at": "2030-01-01T00:00:00Z"})
        self.assertEqual(got["wakes"]["flight:AC1"]["at"], 1893456000.0)
        self.assertEqual(self.requests[-1][:2], ("PUT", f"/apps/{self.app.app_id}/wakes/flight:AC1"))
        self.ok("lifecycle.cancel_wake", {"key": "flight:AC1"})
        self.assertEqual(self.requests[-1][:2], ("DELETE", f"/apps/{self.app.app_id}/wakes/flight:AC1"))

    def test_bad_payloads_never_reach_the_supervisor(self):
        for bad in ({}, {"key": "x"}, {"key": "x", "until": 5}, {"key": "x", "until": "2030-01-01T00:00:00"},
                    {"key": "../other/holds/x", "until": "2030-01-01T00:00:00Z"},
                    {"key": "_x", "until": "2030-01-01T00:00:00Z"}, {"key": "k" * 65, "until": "2030-01-01T00:00:00Z"},
                    {"key": "x", "until": "2030-01-01T00:00:00Z", "reason": 3}):
            self.refused("lifecycle.hold", bad, code="invalid", status=400)
        self.refused("lifecycle.release", {"key": "a/b"}, code="invalid", status=400)
        # Only reads of which image runs (#505's live-image gate) may happen; no hold or release.
        self.assertEqual([r for r in self.requests if r[:2] != ("GET", "/apps")], [])

    def test_supervisor_refusals(self):
        import httpx

        self.reply = httpx.Response(409, json={"detail": "too many holds"})
        resp = self.refused("lifecycle.hold", {"key": "x", "until": "2030-01-01T00:00:00Z"},
                            code="invalid", status=400)
        self.assertIn("too many holds", resp.json()["error"]["message"])
        self.reply = httpx.Response(502, json={"detail": "docker"})
        self.refused("lifecycle.release", {"key": "x"}, code="unavailable", status=503)

    def test_unsupervised_apps_get_a_harmless_answer(self):
        self.app.runtime = AppInstall.EXTERNAL
        save_all(self.app)
        got = self.ok("lifecycle.hold", {"key": "x", "until": "2030-01-01T00:00:00Z"})
        self.assertEqual(got, {"supervised": False, "holds": {}, "wakes": {}})
        self.assertEqual(self.requests, [])


class NotifyPhoneOpTests(RpcTestCase):
    def setUp(self):
        super().setUp()
        from hub_settings import phone

        phone.reset()
        self.addCleanup(phone.reset)
        patcher = mock.patch("hub_settings.phone.send", return_value=(True, None))
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self):
        self.app.granted_permissions = self.app.requested_permissions = [g.NOTIFY_PHONE]
        save_all(self.app)

    def test_needs_the_permission(self):
        self.refused("notify.phone", {"title": "Backup failed", "message": "Disk full"})
        self.send.assert_not_called()
        self.assertTrue(AuditEntry.objects.filter(op="notify.phone", allowed=False).exists())

    def test_sends_as_the_app_with_its_name_and_a_hub_link(self):
        self.grant()
        got = self.ok("notify.phone", {"title": "Backup failed", "message": "Disk full", "key": "disk",
                                       "priority": "high", "click": "/status/?x=1"})
        self.assertEqual(got, {"delivered": True, "reason": None})
        app_id, title, note, click = self.send.call_args.args
        self.assertEqual((app_id, title, click), ("cams", "Cameras", "/apps/cams/status/?x=1"))
        self.assertEqual(note, {"title": "Backup failed", "message": "Disk full", "key": "disk",
                                "priority": "high", "click": "/status/?x=1"})
        self.assertTrue(AuditEntry.objects.filter(op="notify.phone", allowed=True).exists())

    def test_not_sent_is_reported(self):
        self.grant()
        self.send.return_value = (False, "no_topic")
        self.assertEqual(self.ok("notify.phone", {"title": "t", "message": "m"}),
                         {"delivered": False, "reason": "no_topic"})

    def test_bad_payload(self):
        self.grant()
        for bad in ({}, {"title": "t"}, {"title": "x" * 121, "message": "m"},
                    {"title": "t", "message": "m" * 2001}, {"title": "t", "message": "m", "priority": "max"},
                    {"title": "t", "message": "m", "click": "https://evil.example/"},
                    {"title": "t", "message": "m", "click": "/_bare/x"}):
            with self.subTest(bad=bad):
                self.refused("notify.phone", bad, code="invalid", status=400)
        self.send.assert_not_called()


class EventOpTests(RpcTestCase):
    def test_publish_own_namespace_and_grants(self):
        with mock.patch("broker.events_bridge.publish") as pub:
            self.ok("events.publish", {"topic": "cams/motion/front", "data": {"x": 1}})
            self.refused("events.publish", {"topic": "ha/state/lock/front"})
            self.refused("events.publish", {"topic": "weather/x"})
        pub.assert_called_once_with("cams", "cams/motion/front", {"x": 1})

    def test_subscribe_checks_cover(self):
        with mock.patch("broker.events_bridge.set_patterns") as setp:
            self.ok("events.subscribe", {"patterns": ["ha/state/sensor/+", "cams/#"]})
            self.refused("events.subscribe", {"patterns": ["ha/state/#"]})
            self.refused("events.subscribe", {"patterns": ["#"]})
            self.refused("events.subscribe", {"patterns": ["a/#/b"]}, code="invalid", status=400)
        setp.assert_called_once_with("cams", ["cams/#", "ha/state/sensor/+"])

    def test_subscribe_is_stored(self):
        from broker.models import AppSubscription

        with mock.patch("broker.events_bridge.set_patterns"):
            self.ok("events.subscribe", {"patterns": ["cams/#"]})
            self.refused("events.subscribe", {"patterns": ["#"]})
        self.assertEqual(AppSubscription.objects.get(app_id="cams").payload, ["cams/#"])


class RateLimitTests(RpcTestCase):
    def test_burst_then_429(self):
        with mock.patch("broker.ratelimit.time.monotonic", return_value=1000.0):
            statuses = [self.call("state.keys", {"app": "cams"}).status_code for _ in range(65)]
        self.assertEqual(statuses[:60], [200] * 60)
        self.assertIn(429, statuses[60:])
        self.assertTrue(AuditEntry.objects.filter(op="state.keys", detail="rate limited").exists())

    def test_slow_ops_and_per_app(self):
        self.assertEqual(sum(limiter.allow("cams", "speakers.announce", now=100.0) for _ in range(10)), 3)
        self.assertTrue(limiter.allow("other", "speakers.announce", now=100.0))
        self.assertTrue(limiter.allow("cams", "speakers.announce", now=106.0))
        self.assertEqual(sum(limiter.allow("cams", "speakers.play", now=200.0) for _ in range(10)), 3)


class AuditTests(TestCase):
    def test_ring_buffer(self):
        for i in range(120):
            AuditEntry.record("cams", "state.set", True, str(i))
        AuditEntry.trim(keep=50)
        details = list(AuditEntry.objects.order_by("id").values_list("detail", flat=True))
        self.assertEqual(details, [str(i) for i in range(70, 120)])


class QuietHoursOpTests(RpcTestCase):
    def test_needs_no_grant_and_answers_the_sdk_shape(self):
        from datetime import datetime, timezone as dt_tz

        from bdh_sdk import quiet_hours as sdk_quiet

        night = datetime(2026, 12, 22, 23, 30, tzinfo=dt_tz.utc)
        day = datetime(2026, 12, 22, 12, 0, tzinfo=dt_tz.utc)
        with mock.patch("hub.quiet_hours.site_tz", return_value=dt_tz.utc), \
                mock.patch("hub.quiet_hours._window", return_value=((22 * 60, 7 * 60), "default")):
            with mock.patch("django.utils.timezone.now", return_value=night):
                res = self.ok("hub.quiet_hours")
            self.assertEqual(res, {"quiet": True, "from": "22:00", "until": "07:00", "source": "default",
                                   "announce_respects_quiet_hours": True})
            with mock.patch("django.utils.timezone.now", return_value=day):
                self.assertFalse(self.ok("hub.quiet_hours")["quiet"])
        with mock.patch("hub.quiet_hours._window", return_value=((21 * 60 + 5, 6 * 60 + 30), "display")):
            res = self.ok("hub.quiet_hours")
        self.assertEqual((res["from"], res["until"], res["source"]), ("21:05", "06:30", "display"))
        # The SDK's reader accepts it as is.
        with mock.patch("bdh_sdk.rpc.client") as client:
            client.return_value.call.return_value = res
            self.assertEqual(sdk_quiet.now()["source"], "display")

    def test_an_empty_window_is_never_quiet(self):
        with mock.patch("hub.quiet_hours._window", return_value=((0, 0), "display")):
            self.assertFalse(self.ok("hub.quiet_hours")["quiet"])


# Ops bdh_sdk.testing.PERMISSION_RULES knows that this hub doesn't serve yet: the SDK ships first (none now:
# the M5 connector ops are served).
SDK_AHEAD_OPS = {}
# Ops this hub serves that the SDK fake leaves out (ha.ws_commands, which reached all of Home Assistant,
# is no longer an app op).
HUB_ONLY_OPS = {
    "appliances.view": "M8a-1: the hub serves it first; the SDK's FakeBroker gains it with the app's SDK bump",
    "appliances.authorize": "M8a-1: the hub serves it first; the SDK's FakeBroker gains it with the app's SDK bump",
    "appliances.own_open_commands": "M8a-1: the hub serves it first; the SDK's FakeBroker gains it with the app's "
                                    "SDK bump",
    "status.refresh": "M8a-1 (plan §2.10): the hub serves it first; the SDK's FakeBroker gains it in 0.67.0b1",
}


class GrantTests(TestCase):
    def test_grammar(self):
        grants = {"ha.read:sensor.*", "ha.call:light.*", "events.subscribe:ha/state/+/kitchen"}
        self.assertTrue(g.can_read(grants, "sensor.x"))
        self.assertFalse(g.can_read(grants, "switch.sensor"))
        self.assertTrue(g.can_call(grants, "light", "anything"))
        self.assertFalse(g.can_call(grants, "lights", "turn_on"))
        self.assertTrue(g.can_subscribe(grants, "cams", "ha/state/light/kitchen"))
        self.assertTrue(g.can_subscribe(grants, "cams", "ha/state/+/kitchen"))
        self.assertFalse(g.can_subscribe(grants, "cams", "ha/state/#"))
        self.assertTrue(g.can_subscribe(grants, "cams", "cams/+/x"))
        self.assertFalse(g.can_publish(grants, "cams", "cams/+"))

    def test_effective_grants(self):
        install = AppInstall(app_id="x", requested_permissions=["alerts", "speakers"],
                             granted_permissions=["alerts", "media"])
        self.assertEqual(install.grants, frozenset({"alerts"}))

    def test_sdk_fake_broker_mirrors_the_hub(self):
        """bdh_sdk.testing.FakeBroker.for_plugin must refuse what this broker refuses,
        so app tests catch an app relying on an op its manifest doesn't grant."""
        from bdh_sdk import grants as sdk_g
        from bdh_sdk.testing import PERMISSION_RULES

        from broker import rpc

        # Exact parity, except ops on one side only, each listed with why. A listed op that becomes
        # served (or stops being served) fails here, and so does any op that isn't listed.
        self.assertEqual(set(PERMISSION_RULES) - set(rpc.OPS), set(SDK_AHEAD_OPS))
        self.assertEqual(set(rpc.OPS) - set(PERMISSION_RULES), set(HUB_ONLY_OPS))
        for op, why in {**SDK_AHEAD_OPS, **HUB_ONLY_OPS}.items():
            self.assertTrue(why.strip(), op)
        grants = {"ha.read:sensor.*", "ha.read:light.kitchen", "ha.call:light.*",
                  "ha.call:lock.lock", "events.subscribe:ha/state/+/kitchen",
                  "events.publish:shared/#"}
        for eid in ("sensor.x", "switch.sensor", "light.kitchen", "light.den", "", None):
            self.assertEqual(sdk_g.can_read(grants, eid), g.can_read(grants, eid), eid)
        for domain, service in (("light", "turn_on"), ("lights", "turn_on"),
                                ("lock", "lock"), ("lock", "unlock")):
            self.assertEqual(sdk_g.can_call(grants, domain, service),
                             g.can_call(grants, domain, service), (domain, service))
        for pattern in ("ha/state/light/kitchen", "ha/state/#", "cams/+/x", "shared/a", "timers/x"):
            self.assertEqual(sdk_g.can_subscribe(grants, "cams", pattern),
                             g.can_subscribe(grants, "cams", pattern), pattern)
            self.assertEqual(sdk_g.can_publish(grants, "cams", pattern),
                             g.can_publish(grants, "cams", pattern), pattern)


class PortIsolationTests(RpcTestCase):
    def test_broker_only_on_broker_port(self):
        for port in ("80", "8000", "9100"):
            with self.subTest(port=port):
                self.assertEqual(self.call("state.keys", {"app": "cams"}, port=port).status_code, 404)
        self.assertEqual(self.client.get("/", SERVER_PORT="8099").status_code, 404)
        self.assertEqual(self.client.get("/_broker/rpc/", SERVER_PORT="8099").status_code, 404)
        self.assertEqual(self.client.get("/admin/", SERVER_PORT="8099").status_code, 404)
