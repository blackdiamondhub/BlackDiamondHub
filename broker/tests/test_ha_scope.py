"""Scoped Home Assistant writes (plan §4, §6, §9): no HA write path in the
broker reaches an entity outside the app's grant, whatever field or service
it's aimed through; log mode shadows only legacy grants; the swap fence; the
gate to Block; seeds; Save; min_hub."""
import copy
import datetime
import json
import tempfile
from unittest import mock

from bdh_sdk import ha, ha_scope
from django.test import TestCase, override_settings

from broker import catalog, ha_policy, rpc, services
from broker.ratelimit import limiter
from broker.models import (AppInstall, AuditEntry, HaGateWaiver, HaPickState, HaSceneApproval,
                           HaShadowCount, HaTargetPick, HaTargetUse)
from broker.tokens import token_for

from .base import make_install, reset_broker, save_all, start_logging


class FakeHA:
    """One Home Assistant: entity states (attributes) and registry platforms."""

    def __init__(self, states=None, platforms=None):
        self.states = dict(states or {})
        self.platforms = dict(platforms or {})
        self.posted = []
        self.legacy = []
        self.services = {}  # get_services: {domain: {service: {}}}

    def add(self, eid, platform="hue", **attrs):
        self.states[eid] = attrs
        self.platforms[eid] = platform

    def get_entity_state(self, eid, instance=None):
        if eid not in self.states:
            raise ha.HAError(f"{eid} not found")
        return {"entity_id": eid, "state": "on", "attributes": copy.deepcopy(self.states[eid])}

    def get_entity_states(self, ids, instance=None):
        return {i: self.get_entity_state(i) for i in ids if i in self.states}

    def ws_commands(self, *messages, instance=None):
        if messages and messages[0].get("type") == "get_services":
            return [copy.deepcopy(self.services)]
        return [{"entities": [{"ei": e, "pl": p} for e, p in self.platforms.items()]}]

    def post_service(self, domain, service, body, instance=None):
        self.posted.append((domain, service, copy.deepcopy(body), instance))
        return True, None

    def call_service(self, domain, service, entity_id=None, extra=None, instance=None):
        self.legacy.append((domain, service, copy.deepcopy(entity_id), copy.deepcopy(extra), instance))
        return True, None


class HATestCase(TestCase):
    """RPC calls against a :class:`FakeHA`, the hub's default instance "ha"
    and a second instance "other"."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.ha = FakeHA()
        for name in ("get_entity_state", "get_entity_states", "ws_commands", "post_service", "call_service"):
            p = mock.patch(f"bdh_sdk.ha.{name}", getattr(self.ha, name))
            p.start()
            self.addCleanup(p.stop)
        for name, fn in (("default_id", lambda: "ha"), ("exists", lambda i: i in ("ha", "other"))):
            p = mock.patch(f"hub_settings.ha.{name}", fn)
            p.start()
            self.addCleanup(p.stop)
        self.app = make_install(requested=["alerts"], grants=["alerts"])

    def grant(self, *perms, install=None):
        install = install or self.app
        install.requested_permissions = install.granted_permissions = ["alerts", *perms]
        save_all(install)
        return install

    def pick(self, cap, *targets, instance="ha", install=None):
        for t in targets:
            HaTargetPick.objects.get_or_create(install=install or self.app, instance=instance, cap=cap, target=t)

    def call(self, domain, service, entity_id=None, extra=None, token=None, **more):
        limiter.reset()  # these tests make hundreds of calls
        payload = {"domain": domain, "service": service, **more}
        if entity_id is not None:
            payload["entity_id"] = entity_id
        if extra is not None:
            payload["extra_data"] = extra
        return self.client.post("/_broker/rpc/ha.call_service", json.dumps(payload),
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=f"Bearer {token or token_for(self.app)}")

    def assert_ok(self, resp):
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["result"]

    def assert_refused(self, resp, reason=None, status=403):
        self.assertEqual(resp.status_code, status, resp.content)
        err = resp.json()["error"]
        if reason is not None:
            self.assertEqual(err.get("reason"), reason, err)
        return err

    def nothing_sent(self):
        self.assertEqual((self.ha.posted, self.ha.legacy), ([], []))


# What each reviewed service needs in its service data to be valid.
SAMPLE = {
    ("light", "turn_on"): {"brightness_pct": 50},
    ("cover", "set_cover_position"): {"position": 40},
    ("climate", "set_temperature"): {"temperature": 21},
    ("climate", "set_preset_mode"): {"preset_mode": "eco"},
    ("climate", "set_hvac_mode"): {"hvac_mode": "heat"},
    ("number", "set_value"): {"value": 5},
    ("media_player", "volume_set"): {"volume_level": 0.3},
    ("media_player", "volume_mute"): {"is_volume_muted": True},
    ("media_player", "join"): {"group_members": ["media_player.granted2"]},
}


class EveryWritePathTests(HATestCase):
    """The class-level guarantee: table-driven across every reviewed service
    and every way a payload can aim a call."""

    def setUp(self):
        super().setUp()
        for d in {d for d, _ in ha_scope.SERVICES}:
            self.ha.add(f"{d}.granted", platform="homeassistant" if d == "scene" else "hue",
                        **({"entity_id": ["light.granted"]} if d == "scene" else {}))
            self.ha.add(f"{d}.outside")
        self.ha.add("media_player.granted2")

    def grants_for(self, d, s):
        perms = [f"ha.call:{d}.{s}@{d}.granted"]
        if (d, s) == ("media_player", "join"):
            perms.append("ha.call:media_player.join@media_player.granted2")
        return perms

    def setup_service(self, d, s):
        self.ha.posted.clear()
        self.ha.legacy.clear()
        perms = self.grants_for(d, s)
        self.grant(*perms)
        if d == "scene":
            ha_policy.store_exact_scenes(self.app, perms)
        return SAMPLE.get((d, s), {})

    def test_every_reviewed_service_has_a_sample(self):
        for (d, s), spec in ha_scope.SERVICES.items():
            needs = [n for n, f in spec.fields.items() if f.required]
            self.assertTrue(set(needs) <= set(SAMPLE.get((d, s), {})), (d, s, needs))

    def test_the_granted_entity_gets_only_the_checked_body(self):
        for (d, s) in ha_scope.SERVICES:
            with self.subTest(service=f"{d}.{s}"):
                sample = self.setup_service(d, s)
                self.assert_ok(self.call(d, s, f"{d}.granted", sample))
                self.assertEqual(self.ha.posted, [(d, s, {"entity_id": f"{d}.granted", **sample}, "ha")])
                self.assertEqual(self.ha.legacy, [])

    def test_no_field_reaches_outside_the_grant(self):
        for (d, s) in ha_scope.SERVICES:
            sample = self.setup_service(d, s)
            g, o = f"{d}.granted", f"{d}.outside"
            cases = [
                ("outside", o, sample),
                ("list", [g, o], sample),
                ("comma list", f"{g}, {o}", sample),
                ("comma list 2", f"{g},{o}", sample),
                ("all", "all", sample),
                ("none", "none", sample),
                ("glob", f"{d}.*", sample),
                ("template", "{{ states.%s | map(attribute='entity_id') | list }}" % d, sample),
                ("dict target", {"entity_id": o}, sample),
                ("other domain", "lock.front_door", sample),
                ("no target", None, sample),
                ("empty list", [], sample),
                ("data entity_id", g, {**sample, "entity_id": o}),
                ("data target", g, {**sample, "target": {"entity_id": o}}),
                ("data area", g, {**sample, "area_id": "kitchen"}),
                ("data device", g, {**sample, "device_id": "abc"}),
                ("data floor", g, {**sample, "floor_id": "upstairs"}),
                ("data label", g, {**sample, "label_id": "heating"}),
                ("unknown field", g, {**sample, "transition": 1, "flash": "long"}),
                ("data not an object", g, ["x"]),
            ]
            if (d, s) == ("media_player", "join"):
                cases.append(("second target", g, {"group_members": [o]}))
                cases.append(("second target list", g, {"group_members": ["media_player.granted2", o]}))
            for name, target, extra in cases:
                with self.subTest(service=f"{d}.{s}", case=name):
                    err = self.assert_refused(self.call(d, s, target, extra))
                    self.assertIn(err["reason"], ha_scope.REASONS)
                    self.nothing_sent()
            with self.subTest(service=f"{d}.{s}", case="other instance"):
                self.assert_refused(self.call(d, s, g, sample, instance="other"))
                self.nothing_sent()
            with self.subTest(service=f"{d}.{s}", case="unknown instance"):
                self.assert_refused(self.call(d, s, g, sample, instance="nope"), status=400)
                self.nothing_sent()

    def test_services_outside_the_table_are_never_reachable(self):
        """A script, automation or generic service is itself a bypass: no
        scoped grant can name one, and Block refuses the legacy ones."""
        ha_policy._store_mode("enforce")
        for d, s in (("script", "turn_on"), ("script", "bedtime"), ("automation", "trigger"),
                     ("homeassistant", "turn_on"), ("homeassistant", "turn_off"), ("scene", "apply"),
                     ("scene", "create"), ("notify", "notify"), ("notify", "persistent_notification"),
                     ("persistent_notification", "create"), ("tts", "speak"),
                     ("media_player", "play_media"), ("input_boolean", "toggle"), ("light", "blink"),
                     ("climate", "turn_off"), ("switch", "reload")):
            for perms in ([f"ha.call:{d}.*"], [f"ha.call:{d}.{s}"], [f"ha.call:{d}.*@pick:{d}.*"],
                          [f"ha.call:{d}.{s}@{d}.x"], [f"ha.call:{d}.{s}@none"]):
                with self.subTest(service=f"{d}.{s}", grants=perms):
                    self.grant(*perms)
                    self.pick(f"pick:{d}.*", f"{d}.x")
                    self.assert_refused(self.call(d, s, f"{d}.x", {}))
                    self.nothing_sent()

    def test_a_wildcard_admits_only_reviewed_services(self):
        self.grant("ha.call:light.*@pick:light.*")
        self.pick("pick:light.*", "light.granted")
        for s in ha_scope.domain_services("light"):
            self.assert_ok(self.call("light", s, "light.granted"))
        self.ha.posted.clear()
        for s in ("blink", "reload", "turn_on_all"):
            self.assert_refused(self.call("light", s, "light.granted"))
        self.assert_refused(self.call("light", "turn_on", "light.outside"), "out_of_scope")
        self.nothing_sent()

    def test_notify_takes_only_ordinary_messages(self):
        self.grant("ha.call:notify.mobile_app_stefan@none")
        self.assert_ok(self.call("notify", "mobile_app_stefan", extra={"message": "Door left open", "title": "Lodge"}))
        self.assertEqual(self.ha.posted[-1][2], {"message": "Door left open", "title": "Lodge"})
        self.ha.posted.clear()
        for name, svc, target, extra in (
                ("other phone", "mobile_app_guest", None, {"message": "hi there"}),
                ("generic notify", "notify", None, {"message": "hi there"}),
                ("data", "mobile_app_stefan", None, {"message": "hi", "data": {"url": "x"}}),
                ("command", "mobile_app_stefan", None, {"message": "request_location_update"}),
                ("command2", "mobile_app_stefan", None, {"message": " command_launch_app "}),
                ("token", "mobile_app_stefan", None, {"message": "some_new_command"}),
                ("too long", "mobile_app_stefan", None, {"message": "x" * 1001}),
                ("not text", "mobile_app_stefan", None, {"message": ["a"]}),
                ("template", "mobile_app_stefan", None, {"message": "{{ 1 }}"}),
                ("target", "mobile_app_stefan", "notify.x", {"message": "hi there"}),
                ("no message", "mobile_app_stefan", None, {"title": "x"})):
            with self.subTest(name):
                self.assert_refused(self.call("notify", svc, target, extra))
        self.nothing_sent()

    def test_scoped_refusal_is_audited_with_the_reason(self):
        self.grant("ha.call:switch.turn_on@switch.granted")
        err = self.assert_refused(self.call("switch", "turn_on", "switch.outside"), "out_of_scope")
        self.assertEqual(err["code"], "forbidden")
        row = AuditEntry.objects.filter(op="ha.call_service", allowed=False).latest("id")
        self.assertIn("out_of_scope", row.detail)


class ReachTests(HATestCase):
    """Groups, speaker groups and scenes: every effective member is checked
    at call time (plan §4.10 item 2)."""

    def setUp(self):
        super().setUp()
        self.grant("ha.call:light.turn_on@pick:light.*")
        self.pick("pick:light.*", "light.group", "light.a", "light.b", "light.inner")
        for e in ("light.a", "light.b", "light.c"):
            self.ha.add(e)

    def test_a_group_with_an_outside_member_is_refused(self):
        self.ha.add("light.group", platform="group", entity_id=["light.a", "light.b"])
        self.assert_ok(self.call("light", "turn_on", "light.group"))
        self.ha.states["light.group"]["entity_id"].append("light.c")  # membership changed
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        self.assertEqual(len(self.ha.posted), 1)

    def test_nested_groups_and_cycles(self):
        self.ha.add("light.inner", platform="group", entity_id=["light.c"])
        self.ha.add("light.group", platform="group", entity_id=["light.a", "light.inner"])
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        self.ha.states["light.inner"]["entity_id"] = ["light.group"]
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        self.ha.states["light.inner"]["entity_id"] = ["light.b"]
        self.assert_ok(self.call("light", "turn_on", "light.group"))

    def test_membership_that_cant_be_known_is_refused(self):
        self.ha.add("light.group", platform="group")  # no entity_id attribute
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        self.ha.add("light.group", platform="switch_as_x")
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        self.ha.add("light.group", platform="group", entity_id="light.a")  # not a list
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        del self.ha.states["light.group"]  # unreadable
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        self.ha.states["light.group"] = {}
        del self.ha.platforms["light.group"]  # not in the registry
        self.assert_refused(self.call("light", "turn_on", "light.group"), "indirect_target")
        self.nothing_sent()

    def test_speaker_groups(self):
        self.grant("ha.call:media_player.volume_set@pick:media_player.*",
                   "ha.call:media_player.join@media_player.den")
        self.pick("pick:media_player.*", "media_player.den", "media_player.kitchen")
        self.ha.add("media_player.den", group_members=["media_player.den", "media_player.kitchen"])
        self.ha.add("media_player.kitchen")
        self.ha.add("media_player.bedroom")
        self.assert_ok(self.call("media_player", "volume_set", "media_player.den", {"volume_level": 0.2}))
        self.ha.states["media_player.den"]["group_members"].append("media_player.bedroom")
        self.assert_refused(self.call("media_player", "volume_set", "media_player.den",
                                      {"volume_level": 0.2}), "indirect_target")
        self.assert_refused(self.call("media_player", "join", "media_player.den",
                                      {"group_members": ["media_player.bedroom"]}), "out_of_scope")

    def test_a_scene_that_changed_since_approval_is_refused(self):
        self.grant("ha.call:scene.turn_on@approve:scene")
        self.ha.add("scene.movie", platform="homeassistant", entity_id=["light.a", "light.b"])
        ha_policy.save_picks(self.app, "approve:scene", ["scene.movie"], by="admin")
        row = HaSceneApproval.objects.get(scene="scene.movie")
        self.assertEqual(row.members, ["light.a", "light.b"])
        self.assert_ok(self.call("scene", "turn_on", "scene.movie"))
        self.ha.states["scene.movie"]["entity_id"].append("light.c")
        self.assert_refused(self.call("scene", "turn_on", "scene.movie"), "changed")
        # A light group inside a scene counts by what it reaches.
        self.ha.states["scene.movie"]["entity_id"] = ["light.a", "light.b"]
        self.ha.add("light.b", platform="group", entity_id=["light.c"])
        self.assert_refused(self.call("scene", "turn_on", "scene.movie"), "changed")
        self.assertEqual(len(self.ha.posted), 1)

    def test_a_scene_glob_is_never_a_grant(self):
        self.assertIsNotNone(ha_scope.call_grant_problem("ha.call:scene.turn_on@pick:scene.*"))
        self.assertIsNotNone(ha_scope.call_grant_problem("ha.call:script.turn_on@pick:script.*"))
        self.assertIsNotNone(ha_scope.call_grant_problem(
            "ha.call:input_boolean.turn_on@pick:input_boolean.*"))


class ModeTests(HATestCase):
    """Log mode shadows legacy grants only; a scoped grant is enforced in
    every mode (plan §4.10 item 1)."""

    def test_log_runs_a_legacy_call_exactly_as_before(self):
        self.grant("ha.call:switch.turn_on")
        payload = ("switch.anything", {"whatever": [1, {"x": "y"}]})
        self.assertEqual(self.assert_ok(self.call("switch", "turn_on", *payload)), [True, None])
        self.assertEqual(self.ha.legacy, [("switch", "turn_on", payload[0], payload[1], None)])
        self.assertEqual(self.ha.posted, [])
        row = HaShadowCount.objects.get(app_id="cams", kind="legacy")
        self.assertEqual((row.calls, row.would_refuse, row.policy_version), (1, 1, ha_scope.POLICY_VERSION))

    def test_telemetry_failure_never_touches_the_call(self):
        self.grant("ha.call:switch.turn_on")
        with mock.patch.object(ha_policy, "_count", side_effect=RuntimeError("db down")):
            self.assertEqual(self.assert_ok(self.call("switch", "turn_on", "switch.x")), [True, None])
        with mock.patch.object(ha_policy, "shadow", side_effect=RuntimeError("bug")):
            self.assertEqual(self.assert_ok(self.call("switch", "turn_on", "switch.x")), [True, None])
        self.assertEqual(len(self.ha.legacy), 2)
        row = HaShadowCount.objects.get(app_id="cams", kind="legacy")
        # The lost write is counted as a gap with the next one; the failed
        # evaluation as an evaluation error.
        self.assertEqual((row.telemetry_gaps, row.eval_errors), (1, 1))

    def test_switching_to_log_never_reopens_a_scoped_grant(self):
        self.grant("ha.call:switch.turn_on@switch.granted")
        for mode in ("log", "off", "enforce"):
            ha_policy._store_mode(mode)
            with self.subTest(mode=mode):
                self.assert_refused(self.call("switch", "turn_on", "switch.outside"), "out_of_scope")
        self.nothing_sent()

    def test_enforce_and_legacy_refusal(self):
        self.grant("ha.call:switch.turn_on")
        ha_policy._store_mode("enforce")
        self.assert_refused(self.call("switch", "turn_on", "switch.x"), "legacy_grant")
        ha_policy._store_mode("log")
        ha_policy.set_legacy_accept(False)
        self.assert_refused(self.call("switch", "turn_on", "switch.x"), "legacy_grant")
        self.nothing_sent()

    def test_scoped_wins_over_an_overlapping_legacy_grant(self):
        self.grant("ha.call:switch.turn_on", "ha.call:switch.turn_on@switch.granted")
        self.ha.add("switch.granted")
        self.assert_refused(self.call("switch", "turn_on", "switch.outside"), "out_of_scope")
        self.assert_ok(self.call("switch", "turn_on", "switch.granted"))
        self.assertEqual(self.ha.legacy, [])
        # A wildcard legacy grant with an exact scoped one: still scoped.
        self.grant("ha.call:switch.*", "ha.call:switch.turn_on@switch.granted")
        self.assert_refused(self.call("switch", "turn_on", "switch.outside"), "out_of_scope")
        # Legacy plus a scoped grant for another instance: ambiguous, refused.
        self.grant("ha.call:switch.turn_on", "ha.call:switch.turn_on@other:switch.granted")
        self.assert_refused(self.call("switch", "turn_on", "switch.x"), "ambiguous_grant")
        self.assertEqual(self.ha.legacy, [])

    def test_the_migration_decision_is_counted_separately(self):
        self.app.requested_permissions = ["alerts", "ha.call:switch.turn_on@switch.granted"]
        self.app.granted_permissions = ["alerts"]
        self.app.ha_held = ["ha.call:switch.turn_on"]
        save_all(self.app)
        self.ha.add("switch.granted")
        self.assert_ok(self.call("switch", "turn_on", "switch.granted"))
        self.assert_ok(self.call("switch", "turn_on", "switch.outside"))
        legacy = HaShadowCount.objects.get(kind="legacy")
        migration = HaShadowCount.objects.get(kind="migration")
        self.assertEqual((legacy.calls, legacy.would_refuse), (2, 2))
        self.assertEqual((migration.calls, migration.would_refuse), (2, 1))
        self.assertTrue(HaTargetUse.objects.filter(target="switch.outside", would_refuse=True).exists())


    def test_the_shadow_sees_what_a_target_really_reaches(self):
        """A group with a member outside the pending list, or an entity HA
        has no registry entry for, is a would-be refusal in log mode, so the
        gate doesn't pass for an app that Save would break."""
        self.app.requested_permissions = ["alerts", "ha.call:switch.turn_on@switch.group",
                                          "ha.call:switch.turn_on@switch.yaml"]
        self.app.granted_permissions = ["alerts"]
        self.app.ha_held = ["ha.call:switch.turn_on"]
        save_all(self.app)
        self.ha.add("switch.group", platform="group", entity_id=["switch.heater"])
        self.ha.add("switch.heater")
        self.ha.states["switch.yaml"] = {}  # in HA, not in its registry
        self.assert_ok(self.call("switch", "turn_on", "switch.group"))
        self.assert_ok(self.call("switch", "turn_on", "switch.yaml"))
        self.assertEqual(len(self.ha.legacy), 2)  # the calls themselves ran as before
        migration = HaShadowCount.objects.get(kind="migration")
        self.assertEqual((migration.calls, migration.would_refuse), (2, 2))
        reasons = set(HaTargetUse.objects.filter(would_refuse=True).values_list("reason", flat=True))
        self.assertIn("indirect_target", reasons)


class GrantGrammarParityTests(TestCase):
    def test_the_hub_uses_the_sdk_check(self):
        from broker import grants as g

        for grants in ({"ha.call:light.*"}, {"ha.call:light.turn_on@light.a"},
                       {"ha.call:notify.mobile_app_x@none"}, {"ha.call:script.*@pick:script.*"}):
            for d, s in (("light", "turn_on"), ("light", "blink"), ("notify", "mobile_app_x"),
                         ("script", "turn_on")):
                self.assertEqual(g.can_call(grants, d, s), ha_scope.can_call_service(grants, d, s))

    def test_inventory_of_ha_ops(self):
        ha_ops = {op for op in rpc.OPS if op.startswith("ha.")}
        self.assertEqual(ha_ops - set(rpc.OP_CLASS), set(), "classify every ha.* op")
        writes = {op for op, kind in rpc.OP_CLASS.items() if kind == "write"}
        self.assertEqual(writes, {"ha.call_service"})
        self.assertNotIn("ha.ws_commands", rpc.OPS)


class SeedTests(TestCase):
    """Seeds are per site: each hub sees only its own site's table."""

    SERVICE = {"switch": "turn_on", "light": "turn_on", "cover": "open_cover", "notify": "*"}

    @staticmethod
    def all_seeds():
        """Every (site, app, cap, target) in every site's table."""
        return [(slug, app, cap, t) for slug, table in ha_policy.SEEDS_BY_SITE.items()
                for app, caps in table.items() for cap, targets in caps.items() for t in targets]

    def grant_for(self, cap):
        if cap == "approve:scene":
            return "ha.call:scene.turn_on@approve:scene"
        domain = cap[5:].split(".", 1)[0]
        return f"ha.call:{domain}.{self.SERVICE[domain]}@{cap}"

    def proposed_at(self, slug, app, cap):
        """What apply_seeds offers ``app``'s ``cap`` on a hub at ``slug``, and
        what it asked Home Assistant about (everything asked about exists)."""
        asked = []

        def exists(cap_, targets, inst):
            asked.extend(targets)
            return set(targets)

        install = make_install(app_id=app, requested=[self.grant_for(cap)], grants=[])
        try:
            with override_settings(HUB_SITE=slug), mock.patch("hub_settings.ha.default_id", lambda: "ha"):
                ha_policy.apply_seeds(install, exists)
                st = HaPickState.objects.get(install=install, cap=cap)  # the cap was seen
                return list(st.proposed), asked
        finally:
            install.delete()

    def test_every_table_belongs_to_a_real_site(self):
        from hub.site import SITES_DIR

        for slug in ha_policy.SEEDS_BY_SITE:
            self.assertTrue((SITES_DIR / slug / "site.toml").is_file(), slug)

    def test_the_site_is_read_when_seeding_not_at_import(self):
        for slug in ha_policy.SEEDS_BY_SITE:
            with override_settings(HUB_SITE=slug):
                self.assertEqual(ha_policy.site(), slug)
                self.assertIs(ha_policy.site_seeds(), ha_policy.SEEDS_BY_SITE[slug])

    def test_seeds_never_include_the_hot_tub(self):
        for slug, app, cap, t in self.all_seeds():
            self.assertNotIn(t, ha_policy.NEVER_SEED, (slug, app, cap))
            self.assertFalse(set(ha_policy.seed_for(app, cap, slug)) & ha_policy.NEVER_SEED, (slug, app, cap))
        with mock.patch.dict(ha_policy.SEEDS_BY_SITE,
                             {"sunpeaks": {"x": {"pick:switch.*": ("switch.smart_outlet_2_socket_2",)}}}):
            self.assertEqual(ha_policy.seed_for("x", "pick:switch.*", "sunpeaks"), ())

    def test_seeds_are_valid_and_fit_their_cap(self):
        from fnmatch import fnmatchcase

        for slug, app, cap, t in self.all_seeds():
            pattern = cap[5:] if cap.startswith("pick:") else "scene.*"
            self.assertTrue(ha_scope._ENTITY_RE.fullmatch(t) and fnmatchcase(t, pattern), (slug, app, t))

    def test_each_site_seeds_from_its_own_table(self):
        """Every seed of every site is offered there, checked against that
        site's own table, and nothing else is."""
        pairs = {(app, cap) for _, app, cap, _ in self.all_seeds()}
        for slug, table in ha_policy.SEEDS_BY_SITE.items():
            for app, cap in sorted(pairs):
                own = [t for t in table.get(app, {}).get(cap, ()) if t not in ha_policy.NEVER_SEED]
                with override_settings(HUB_SITE=slug):
                    self.assertEqual(list(ha_policy.seed_for(app, cap)), own, (slug, app, cap))
                proposed, asked = self.proposed_at(slug, app, cap)
                self.assertEqual((proposed, asked), (own, own), (slug, app, cap))

    def test_no_seed_reaches_a_site_it_isnt_listed_for(self):
        sites = list(ha_policy.SEEDS_BY_SITE)
        self.assertGreater(len(sites), 1)
        for slug, app, cap, t in self.all_seeds():
            for other in sites:
                if t in ha_policy.SEEDS_BY_SITE[other].get(app, {}).get(cap, ()):
                    continue
                self.assertNotIn(t, ha_policy.seed_for(app, cap, other), (slug, other, app, t))
                proposed, asked = self.proposed_at(other, app, cap)
                self.assertNotIn(t, proposed + asked, (slug, other, app, t))

    def test_mercer_island_seeds_only_the_screens_phone(self):
        mi = ha_policy.SEEDS_BY_SITE["mercerisland"]
        self.assertEqual(mi, {"unifi_screens": {"pick:notify.*": ("notify.mobile_app_stefan",)}})
        for app in ("device_control", "frame", "sentinel"):
            for cap in ha_policy.SEEDS_BY_SITE["sunpeaks"][app]:
                self.assertEqual(self.proposed_at("mercerisland", app, cap), ([], []), (app, cap))

    def test_an_unknown_site_gets_no_seeds(self):
        pairs = {(app, cap) for _, app, cap, _ in self.all_seeds()}
        for slug in ("nowhere", "", "SunPeaks", "sunpeaks "):
            self.assertEqual(ha_policy.site_seeds(slug), {}, repr(slug))
            for app, cap in sorted(pairs):
                self.assertEqual(ha_policy.seed_for(app, cap, slug), (), (slug, app, cap))
                proposed, asked = self.proposed_at(slug, app, cap)
                self.assertEqual((proposed, asked), ([], []), (slug, app, cap))

    @override_settings(HUB_SITE="sunpeaks")
    def test_seeds_apply_once_and_only_what_exists(self):
        install = make_install(app_id="frame", requested=["ha.call:switch.turn_on@pick:switch.*"], grants=[])
        calls = []

        def exists(cap, targets, inst):
            calls.append((cap, inst))
            return {t for t in targets if t != "switch.office_tv_socket_1"}

        with mock.patch("hub_settings.ha.default_id", lambda: "ha"):
            ha_policy.apply_seeds(install, exists)
            want = [t for t in ha_policy.SEEDS_BY_SITE["sunpeaks"]["frame"]["pick:switch.*"]
                    if t != "switch.office_tv_socket_1"]
            st = HaPickState.objects.get(install=install)
            self.assertEqual((st.proposed, st.missing, st.confirmed_at),
                             (want, ["switch.office_tv_socket_1"], None))
            self.assertEqual(ha_policy.proposal(install, "pick:switch.*"), want)
            self.assertFalse(HaTargetPick.objects.exists())  # a proposal authorizes nothing
            ha_policy.save_picks(install, "pick:switch.*", want[1:], by="stefan")
            ha_policy.apply_seeds(install, exists)  # once per list ever: a removed pick isn't brought back
            self.assertNotIn(want[0], HaTargetPick.objects.values_list("target", flat=True))
            self.assertEqual(ha_policy.proposal(install, "pick:switch.*"), [])
            self.assertEqual(calls, [("pick:switch.*", "ha")])


class GateTests(TestCase):
    def setUp(self):
        self.today = datetime.date(2026, 12, 20)
        start_logging(self.today - datetime.timedelta(days=10))
        self.app = make_install(app_id="frame", requested=["ha.call:switch.turn_on@pick:switch.*"],
                                grants=["ha.call:switch.turn_on@pick:switch.*"])

    def day(self, n):
        return self.today - datetime.timedelta(days=n)

    def count(self, n, app="frame", kind="scoped", rev=None, **kw):
        if rev is None:
            install = AppInstall.objects.filter(app_id=app).first()
            rev = ha_policy.revision(install) if install else ""
        HaShadowCount.objects.create(app_id=app, day=self.day(n), policy_version=ha_scope.POLICY_VERSION,
                                     kind=kind, revision=rev, **{"calls": 1, **kw})

    def gate(self):
        return ha_policy.gate(self.today)

    def test_seven_clean_days_pass(self):
        for n in range(1, 9):
            self.count(n)
        self.assertTrue(self.gate()["ok"], self.gate())

    def test_too_new_and_resets(self):
        start_logging(self.day(4))  # three complete days since entering log mode
        for n in range(1, 4):
            self.count(n)
        self.assertEqual([p["kind"] for p in self.gate()["problems"]], ["too_new"])
        start_logging(self.day(10))
        for n in range(1, 9):
            self.count(n)
        for field in ("would_refuse", "eval_errors", "telemetry_gaps"):
            with self.subTest(field):
                HaShadowCount.objects.filter(kind="bad").delete()
                self.count(3, kind="bad", **{field: 1})
                g = self.gate()
                self.assertFalse(g["ok"])
                self.assertEqual(g["clean_since"], self.day(2))

    def test_migration_rows_and_older_policy_versions_dont_count(self):
        for n in range(1, 9):
            self.count(n)
        self.count(2, kind="migration", would_refuse=1)
        HaShadowCount.objects.create(app_id="frame", day=self.day(2), policy_version=ha_scope.POLICY_VERSION - 1,
                                     kind="scoped", calls=1, would_refuse=1)
        self.assertTrue(self.gate()["ok"], self.gate())

    def test_an_unexercised_app_blocks_until_waived(self):
        for n in range(1, 9):
            self.count(n)
        make_install(app_id="flights", requested=["ha.call:switch.turn_on@switch.x"],
                     grants=["ha.call:switch.turn_on@switch.x"])
        self.assertEqual(self.gate()["problems"], [{"kind": "unexercised", "app_id": "flights"}])
        ha_policy.waive("flights", by="stefan")
        self.assertTrue(self.gate()["ok"])
        self.assertEqual(next(a for a in self.gate()["apps"] if a["app_id"] == "flights")["waived_by"], "stefan")
        ha_policy.unwaive("flights", by="stefan")
        self.assertFalse(self.gate()["ok"])

    def test_declared_paths_need_coverage(self):
        self.app.manifest = {**(self.app.manifest or {}), "ha_paths": ["nightly", "on_tap"]}
        save_all(self.app)
        for n in range(1, 9):
            self.count(n)
        self.count(3, kind="path:nightly")
        apps = self.gate()["apps"]
        self.assertEqual(apps[0]["missing_paths"], ["on_tap"])
        self.count(4, kind="path:on_tap")
        self.assertTrue(self.gate()["ok"])

    def test_a_restart_is_not_a_gap_but_a_lost_write_is(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(self.settings(BDH_CATALOG_CACHE_DIR=tmp.name))
        ha_policy._gaps.clear()

        def restart():  # what a deploy does: the exit hook, then a fresh process
            ha_policy._save_gaps_at_exit()
            ha_policy._gaps.clear()

        def write(n):
            with mock.patch.object(ha_policy, "today", return_value=self.day(n)):
                ha_policy.record(self.app, kind="scoped", instance="ha", domain="switch",
                                 service="turn_on", targets=("switch.a",))

        for n in range(9, 0, -1):
            write(n)
            restart()  # a deploy every day
        self.assertTrue(self.gate()["ok"], self.gate())
        # A write whose telemetry is lost, then a restart before the next one:
        # the gap survives the restart and resets the window.
        with mock.patch.object(ha_policy, "_count", side_effect=RuntimeError("db down")):
            write(3)
        restart()
        write(2)
        g = self.gate()
        self.assertFalse(g["ok"])
        self.assertEqual(g["clean_since"], self.day(1))
        self.assertEqual(HaShadowCount.objects.get(day=self.day(2), kind="scoped").telemetry_gaps, 1)

    def test_an_app_on_a_legacy_grant_blocks(self):
        for n in range(1, 9):
            self.count(n)
        self.app.granted_permissions = self.app.requested_permissions = ["ha.call:switch.turn_on"]
        save_all(self.app)
        self.assertIn({"kind": "legacy", "app_id": "frame"}, self.gate()["problems"])


class MinHubTests(TestCase):
    def test_entries_for_a_newer_hub_are_refused(self):
        from .test_supervisor import version

        base = version("2.0.0")
        self.assertTrue(catalog.compatible(base)[0])
        self.assertTrue(catalog.compatible({**base, "min_hub": catalog.HUB_LEVEL})[0])
        for bad in (catalog.HUB_LEVEL + 1, 0, "1", True, None):
            self.assertEqual(catalog.compatible({**base, "min_hub": bad}), (False, catalog.NEEDS_HUB), bad)
