"""Scoped HA writes against a real Home Assistant (plan §9, the builder.mi
fixture): the checked payloads are ones HA accepts, a refusal changes
nothing in HA, and groups, template entities, scenes and speaker groups
look the way the policy expects. Runs only when HA_FIXTURE_URL and
HA_FIXTURE_TOKEN point at the isolated fixture (see the plan's runbook);
never at a real hub's HA."""
import base64
import json
import os
import time
import unittest
from unittest import mock

import requests
from bdh_sdk import ha, ha_scope
from django.test import TestCase, tag

from broker import ha_policy
from broker.models import HaSceneApproval
from broker.ratelimit import limiter
from broker.tokens import token_for

from .base import make_install, reset_broker, save_all

URL, TOKEN = os.environ.get("HA_FIXTURE_URL", ""), os.environ.get("HA_FIXTURE_TOKEN", "")

# For every reviewed service: a demo entity and service data the real HA accepts.
CALLS = {
    ("climate", "set_hvac_mode"): ("climate.hvac", {"hvac_mode": "heat"}),
    ("climate", "set_preset_mode"): ("climate.ecobee", {"preset_mode": "eco"}),
    ("climate", "set_temperature"): ("climate.heatpump", {"temperature": 21}),
    ("cover", "close_cover"): ("cover.hall_window", None),
    ("cover", "open_cover"): ("cover.hall_window", None),
    ("cover", "set_cover_position"): ("cover.hall_window", {"position": 40}),
    ("cover", "stop_cover"): ("cover.hall_window", None),
    ("input_boolean", "turn_on"): ("input_boolean.away_mode", None),
    ("input_boolean", "turn_off"): ("input_boolean.away_mode", None),
    ("light", "toggle"): ("light.bed_light", None),
    ("light", "turn_off"): ("light.bed_light", None),
    ("light", "turn_on"): ("light.bed_light", {"brightness": 128}),
    ("media_player", "join"): ("media_player.walkman", {"group_members": ["media_player.kitchen"]}),
    ("media_player", "unjoin"): ("media_player.walkman", None),
    ("media_player", "media_next_track"): ("media_player.walkman", None),
    ("media_player", "media_pause"): ("media_player.walkman", None),
    ("media_player", "media_play"): ("media_player.walkman", None),
    ("media_player", "media_previous_track"): ("media_player.walkman", None),
    ("media_player", "volume_mute"): ("media_player.walkman", {"is_volume_muted": True}),
    ("media_player", "volume_set"): ("media_player.walkman", {"volume_level": 0.3}),
    ("number", "set_value"): ("number.volume", {"value": 40}),
    ("scene", "turn_on"): ("scene.movie", None),
    ("switch", "toggle"): ("switch.decorative_lights", None),
    ("switch", "turn_off"): ("switch.decorative_lights", None),
    ("switch", "turn_on"): ("switch.decorative_lights", None),
}


def _attr(name, want):
    return lambda before, after: after["attributes"].get(name) == want


def _state_in(*states):
    return lambda before, after: after["state"] in states


def _flipped(before, after):
    return after["state"] != before["state"]


def _changed(before, after):
    return after["last_updated"] != before["last_updated"]


# What each reviewed call visibly does to its entity in the real HA (a
# representative state change; ``before``/``after`` are its state objects).
EFFECT = {
    ("climate", "set_hvac_mode"): _state_in("heat"),
    ("climate", "set_preset_mode"): _attr("preset_mode", "eco"),
    ("climate", "set_temperature"): _attr("temperature", 21),
    ("cover", "close_cover"): _state_in("closing", "closed"),
    ("cover", "open_cover"): _state_in("opening", "open"),
    ("cover", "set_cover_position"): _state_in("opening", "closing", "open"),
    ("cover", "stop_cover"): _state_in("open", "closed"),
    ("input_boolean", "turn_on"): _state_in("on"),
    ("input_boolean", "turn_off"): _state_in("off"),
    ("light", "toggle"): _flipped,
    ("light", "turn_off"): _state_in("off"),
    ("light", "turn_on"): lambda b, a: a["state"] == "on" and a["attributes"].get("brightness") == 128,
    ("media_player", "join"): lambda b, a: "media_player.kitchen" in (a["attributes"].get("group_members") or ()),
    ("media_player", "unjoin"): lambda b, a: "media_player.kitchen" not in (a["attributes"].get("group_members")
                                                                           or ()),
    ("media_player", "media_next_track"): _changed,
    ("media_player", "media_pause"): _state_in("paused"),
    ("media_player", "media_play"): _state_in("playing"),
    ("media_player", "media_previous_track"): _changed,
    ("media_player", "volume_mute"): _attr("is_volume_muted", True),
    ("media_player", "volume_set"): _attr("volume_level", 0.3),
    ("number", "set_value"): lambda b, a: float(a["state"]) == 40,
    ("scene", "turn_on"): _flipped,  # a scene's state is when it was last activated
    ("switch", "toggle"): _flipped,
    ("switch", "turn_off"): _state_in("off"),
    ("switch", "turn_on"): _state_in("on"),
}


class Fixture:
    def instances(self):
        return [{"id": "ha", "name": "Fixture", "site": "", "default": True}]

    def connection(self, instance=None):
        if instance not in (None, "ha"):
            raise ha.HAError(f"unknown Home Assistant instance {instance!r}")
        return URL, TOKEN


def direct(method, path, **kw):
    """Straight to the fixture with its owner token (test setup only)."""
    resp = requests.request(method, URL + path, headers={"Authorization": "Bearer " + TOKEN}, timeout=15, **kw)
    resp.raise_for_status()
    return resp.json() if resp.content else None


# A run of the whole suite takes minutes; the fixture token must outlive it.
MIN_TOKEN_LIFE = 6 * 3600


def token_life(token):
    """Seconds until ``token`` (an HA JWT) expires; None when it carries no
    expiry it can be read from."""
    try:
        body = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return float(claims["exp"]) - time.time()
    except (IndexError, ValueError, KeyError, TypeError):
        return None


def state(eid):
    return direct("GET", f"/api/states/{eid}")


# The demo's speakers have no entity-registry entry (no unique_id), which the
# policy refuses (test_an_unregistered_entity_is_refused). Tests about
# payloads and speaker groups treat them as registered demo entities.
SPEAKERS = ("media_player.walkman", "media_player.kitchen", "media_player.living_room")


def speakers_registered():
    real = ha_policy.Reader.platform

    def platform(self, eid):
        return "demo" if eid in SPEAKERS else real(self, eid)

    return mock.patch.object(ha_policy.Reader, "platform", platform)


@tag("ha_fixture")
@unittest.skipUnless(URL and TOKEN, "needs the isolated HA fixture (HA_FIXTURE_URL, HA_FIXTURE_TOKEN)")
class RealHATests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A token that runs out mid-run makes every later test 401 (a flaky
        # fixture): refuse one that expires within MIN_TOKEN_LIFE, up front.
        left = token_life(TOKEN)
        if left is not None and left < MIN_TOKEN_LIFE:
            raise AssertionError(f"the HA fixture token expires in {int(left)} s; rerun ha.sh "
                                 "(it mints a long-lived token)")

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        old = ha._provider
        ha.set_provider(Fixture())
        self.addCleanup(ha.set_provider, old)
        for name, fn in (("default_id", lambda: "ha"), ("exists", lambda i: i == "ha")):
            p = mock.patch(f"hub_settings.ha.{name}", fn)
            p.start()
            self.addCleanup(p.stop)
        ha_policy._store_mode("enforce")
        self.app = make_install(app_id="hello", requested=["alerts"], grants=["alerts"])

    def grant(self, *perms):
        self.app.requested_permissions = self.app.granted_permissions = ["alerts", *perms]
        save_all(self.app)

    def rpc(self, op, payload):
        limiter.reset()
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                SERVER_PORT="8099", HTTP_AUTHORIZATION=f"Bearer {token_for(self.app)}")

    def call(self, domain, service, entity_id, extra=None):
        payload = {"domain": domain, "service": service, "entity_id": entity_id}
        if extra is not None:
            payload["extra_data"] = extra
        return self.rpc("ha.call_service", payload)

    def assert_refused(self, resp, reason=None):
        self.assertEqual(resp.status_code, 403, resp.content)
        if reason:
            self.assertEqual(resp.json()["error"].get("reason"), reason, resp.content)

    def test_every_reviewed_service_is_accepted_by_real_ha(self):
        self.assertEqual(set(CALLS), set(ha_scope.SERVICES))
        grants = {f"ha.call:{d}.{s}@{e}" for (d, s), (e, _) in CALLS.items() if d != "scene"}
        grants |= {"ha.call:media_player.join@media_player.kitchen", "ha.call:media_player.unjoin@media_player.kitchen",
                   "ha.call:scene.turn_on@scene.movie", "ha.call:light.turn_on@light.kitchen_lights",
                   "ha.call:switch.turn_off@switch.decorative_lights"}
        self.grant(*sorted(grants))
        ha_policy.store_exact_scenes(self.app, sorted(grants))
        self.enterContext(speakers_registered())
        self.assertEqual(set(EFFECT), set(CALLS))
        direct("POST", "/api/services/media_player/media_play", json={"entity_id": "media_player.walkman"})
        direct("POST", "/api/services/cover/close_cover", json={"entity_id": "cover.hall_window"})
        time.sleep(1)

        def run(d, s, eid, extra):
            with self.subTest(f"{d}.{s}"):
                before = state(eid)
                time.sleep(0.05)  # so last_updated can differ
                resp = self.call(d, s, eid, extra)
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertIs(resp.json()["result"][0], True, resp.content)  # HA itself said yes
                after = before
                for _ in range(30):  # the effect, as the real HA shows it
                    after = state(eid)
                    if EFFECT[(d, s)](before, after):
                        break
                    time.sleep(0.2)
                self.assertTrue(EFFECT[(d, s)](before, after), (d, s, before, after))

        for (d, s), (eid, extra) in CALLS.items():
            if (d, s) == ("media_player", "unjoin"):
                continue  # after join below
            run(d, s, eid, extra)
            if (d, s) == ("media_player", "join"):
                run("media_player", "unjoin", eid, None)

    def test_real_ha_state_follows_and_refusals_change_nothing(self):
        self.grant("ha.call:light.turn_on@light.bed_light", "ha.call:light.turn_off@light.bed_light")
        self.assertEqual(self.call("light", "turn_off", "light.bed_light").status_code, 200)
        self.assertEqual(state("light.bed_light")["state"], "off")
        self.assertEqual(self.call("light", "turn_on", "light.bed_light").status_code, 200)
        self.assertEqual(state("light.bed_light")["state"], "on")
        direct("POST", "/api/services/light/turn_on", json={"entity_id": "light.kitchen_lights"})
        for target in ("light.kitchen_lights", ["light.bed_light", "light.kitchen_lights"], "all",
                       "light.bed_light,light.kitchen_lights"):
            with self.subTest(target):
                self.assert_refused(self.call("light", "turn_off", target))
        for extra in ({"area_id": "kitchen"}, {"entity_id": "light.kitchen_lights"},
                      {"device_id": "x"}, {"label_id": "x"}, {"floor_id": "x"}):
            with self.subTest(extra):
                self.assert_refused(self.call("light", "turn_off", "light.bed_light", extra) if "entity_id" not in extra
                                    else self.rpc("ha.call_service", {"domain": "light", "service": "turn_off",
                                                                      "extra_data": extra}))
        self.assertEqual(state("light.kitchen_lights")["state"], "on")
        self.assertEqual(state("light.bed_light")["state"], "on")

    def test_registry_platforms_as_the_policy_reads_them(self):
        reader = ha_policy.Reader("ha")
        self.assertEqual((reader.platform("light.upstairs"), reader.platform("switch.opaque"),
                          reader.platform("light.bed_light")), ("group", "template", "demo"))

    def test_a_light_group_needs_every_member(self):
        self.grant("ha.call:light.turn_off@light.upstairs")
        self.assert_refused(self.call("light", "turn_off", "light.upstairs"), "indirect_target")
        self.grant("ha.call:light.turn_off@light.upstairs", "ha.call:light.turn_off@light.bed_light",
                   "ha.call:light.turn_off@light.ceiling_lights")
        self.assertEqual(self.call("light", "turn_off", "light.upstairs").status_code, 200)

    def test_a_template_entity_is_refused_even_when_named(self):
        self.grant("ha.call:switch.turn_on@switch.opaque")
        self.assert_refused(self.call("switch", "turn_on", "switch.opaque"), "indirect_target")

    def test_an_old_style_group_with_a_loop_is_refused(self):
        reader = ha_policy.Reader("ha")
        with self.assertRaises(ha_scope.ScopeError) as ctx:
            ha_policy.reach(reader, "group.loop_a")
        self.assertEqual(ctx.exception.reason, "indirect_target")

    def test_a_scene_that_changed_since_approval_is_refused(self):
        direct("POST", "/api/services/scene/create",
               json={"scene_id": "hat_dyn", "entities": {"light.kitchen_lights": "on"}})
        grant = "ha.call:scene.turn_on@scene.hat_dyn"
        self.grant(grant, "ha.call:light.turn_on@light.kitchen_lights")
        ha_policy.store_exact_scenes(self.app, [grant])
        row = HaSceneApproval.objects.get(scene="scene.hat_dyn")
        self.assertEqual(row.members, ["light.kitchen_lights"])
        self.assertEqual(self.call("scene", "turn_on", "scene.hat_dyn").status_code, 200)
        direct("POST", "/api/services/scene/create",
               json={"scene_id": "hat_dyn", "entities": {"light.kitchen_lights": "on", "switch.ac": "on"}})
        self.assert_refused(self.call("scene", "turn_on", "scene.hat_dyn"), "changed")
        self.assertEqual(state("switch.ac")["state"], "off")

    def test_an_unregistered_entity_is_refused(self):
        self.grant("ha.call:media_player.media_pause@media_player.walkman")
        err = self.call("media_player", "media_pause", "media_player.walkman")
        self.assert_refused(err, "indirect_target")
        self.assertIn("registry", err.json()["error"]["message"])

    def test_a_speaker_group_needs_every_member(self):
        self.enterContext(speakers_registered())
        self.grant("ha.call:media_player.media_pause@media_player.walkman")
        direct("POST", "/api/services/media_player/join",
               json={"entity_id": "media_player.walkman", "group_members": ["media_player.kitchen"]})
        self.addCleanup(direct, "POST", "/api/services/media_player/unjoin",
                        json={"entity_id": "media_player.walkman"})
        time.sleep(0.5)
        self.assertIn("media_player.kitchen", state("media_player.walkman")["attributes"]["group_members"])
        self.assert_refused(self.call("media_player", "media_pause", "media_player.walkman"), "indirect_target")
        self.grant("ha.call:media_player.join@media_player.walkman")
        self.assert_refused(self.call("media_player", "join", "media_player.walkman",
                                      {"group_members": ["media_player.living_room"]}))

    def test_uploads_land_in_the_apps_own_folder(self):
        self.grant("media")
        resp = self.rpc("ha.upload_media", {"folder": "snaps", "filename": "a.jpg", "content_type": "image/jpeg",
                                            "data": base64.b64encode(b"jpeg").decode()})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["result"], "media-source://media_source/local/bdh/apps/hello/snaps/a.jpg")
        resp = self.rpc("ha.upload_media", {"folder": "../../x", "filename": "a.jpg", "content_type": "image/jpeg",
                                            "data": base64.b64encode(b"jpeg").decode()})
        self.assertEqual(resp.status_code, 400, resp.content)

    def test_get_static_is_an_unauthenticated_get_on_the_real_transport(self):
        # SDK get_static sends no token, so HA's media files (even the app's
        # own uploads) can't be fetched with it: the hub refuses them; a
        # speaker's art URL carries its own token and works.
        self.grant("media", "ha.read:media_player.*")
        self.assert_refused(self.rpc("ha.get_static", {"path": "/media/local/bdh/apps/hello/snaps/a.jpg"}))
        self.assertEqual(requests.get(URL + "/media/local/bdh/apps/hello/snaps/a.jpg", timeout=10).status_code,
                         401)
        pic = state("media_player.walkman")["attributes"].get("entity_picture")
        self.assertTrue(pic and pic.startswith("/api/media_player_proxy/media_player.walkman?"), pic)
        resp = self.rpc("ha.get_static", {"path": pic})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(base64.b64decode(resp.json()["result"]))
        self.assert_refused(self.rpc("ha.get_static", {"path": "/api/states"}))
