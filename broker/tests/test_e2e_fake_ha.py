"""The e2e fake Home Assistant answers like a real one for every check the broker makes.

stack-e2e's caps suite runs its producer app against ``tests/e2e/fake_ha.py``. A
broker check that asks Home Assistant something (is ``tts.e2e`` an entity? which
entities does this target reach?) only passes there if the fake answers the way
a real Home Assistant does, and a gap in the fake shows up as a red stack run long
after the check was written. ``ha.get_tts`` checks its engine is an entity, as
real ones are (``tts.google_translate_en_com``, ``tts.piper``); the fake had no
``tts.*`` entity, so the caps suite failed on the hub PR.

So here, in the unit suite: every ``ha.*`` call the e2e producer expects to
succeed (each ``ok(PRODUCER, "ha.…", payload)`` in ``capabilities_test.py``, read
from the file, so a new one is covered as soon as it's written) is made through
the broker, with the producer's own grants, against the fake itself, on loopback.
"""
import ast
import asyncio
import base64
import importlib.util
import json
import re
import threading
from pathlib import Path

from django.test import TestCase

from hub_settings import ha as hub_ha
from hub_settings import vault
from hub_settings.models import HAInstance

from broker.ratelimit import limiter

from .base import auth, make_install, manifest, reset_broker

E2E = Path(__file__).resolve().parents[2] / "tests" / "e2e"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"e2e_{name}", E2E / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fake_ha = _load("fake_ha")
variants = _load("variants")


class _Placeholder(dict):
    """Names in a payload that the test sets at run time (NONCE, tag): any string will do."""

    def __missing__(self, name):
        return "e2e"


def producer_ha_calls(source=None):
    """``[(line, op, payload)]`` for every ``ok(PRODUCER, "ha.…", payload)`` in capabilities_test.py."""
    source = source if source is not None else (E2E / "capabilities_test.py").read_text(encoding="utf-8")
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ok" and len(node.args) >= 2
                and getattr(node.args[0], "id", None) == "PRODUCER" and isinstance(node.args[1], ast.Constant)):
            continue
        op = node.args[1].value
        if not op.startswith("ha."):
            continue
        payload = {}
        if len(node.args) > 2:
            names = _Placeholder(base64=base64, json=json)
            payload = eval(compile(ast.Expression(node.args[2]), "capabilities_test.py", "eval"), {}, names)  # noqa: S307
        found.append((node.lineno, op, payload))
    return sorted(found)


class FakeHA:
    """tests/e2e/fake_ha.py's app, served on a free loopback port from a thread."""

    def __enter__(self):
        from aiohttp import web

        self.loop = asyncio.new_event_loop()
        started = threading.Event()

        async def start():
            self.runner = web.AppRunner(fake_ha.app())
            await self.runner.setup()
            site = web.TCPSite(self.runner, "127.0.0.1", 0)
            await site.start()
            self.url = "http://127.0.0.1:%d" % self.runner.addresses[0][1]
            started.set()

        self.thread = threading.Thread(target=lambda: (self.loop.run_until_complete(start()), self.loop.run_forever()),
                                       daemon=True)
        self.thread.start()
        if not started.wait(10):
            raise RuntimeError("the fake Home Assistant didn't start")
        return self

    def __exit__(self, *exc):
        asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


class ProducerAgainstFakeHATests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        hub_ha.clear()
        self.addCleanup(hub_ha.clear)
        fake = FakeHA().__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
        # Saved as run_stack.sh saves it (Settings -> Home Assistant).
        HAInstance.objects.create(id="ha", name="Home Assistant", url=fake.url, is_default=True)
        vault.set_secret(hub_ha.VAULT_OWNER, hub_ha.token_name("ha"), fake_ha.TOKEN)
        grants = list(variants.PRODUCER_PERMISSIONS)
        self.producer = make_install("e2e_producer", manifest=manifest(id="e2e_producer", permissions=grants),
                                     grants=grants)

    def refusals(self, calls):
        found = []
        for line, op, payload in calls:
            limiter.reset()
            resp = self.client.post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                                    SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.producer))
            body = resp.json()
            if not body.get("ok"):
                error = body.get("error") if isinstance(body.get("error"), dict) else {}
                found.append((line, op, error.get("code"), error.get("message")))
        return found

    def test_the_table_is_read(self):
        ops = {op for _, op, _ in producer_ha_calls()}
        # The ones the caps suite has today; more is fine, fewer means the parser lost them.
        self.assertLessEqual({"ha.get_entity_state", "ha.call_service", "ha.registry", "ha.upload_media",
                              "ha.get_tts"}, ops)

    def test_every_producer_ha_call_passes_against_the_fake(self):
        self.assertEqual(self.refusals(producer_ha_calls()), [])

    def test_the_fake_has_a_tts_engine_entity(self):
        # Real Home Assistant lists each TTS engine in /api/states as tts.<name>.
        self.assertTrue([e for e in fake_ha.STATES if e.startswith("tts.")])
        self.assertTrue([e for e in fake_ha.ENTITIES if e["entity_id"].startswith("tts.")])

    def test_control_a_fake_without_the_engine_is_caught(self):
        from unittest import mock

        with mock.patch.dict(fake_ha.STATES):
            fake_ha.STATES.pop("tts.e2e")
            found = self.refusals(producer_ha_calls())
        self.assertEqual([(op, code) for _, op, code, _ in found], [("ha.get_tts", "invalid")])

    def test_control_the_parser_finds_a_new_call(self):
        calls = producer_ha_calls('ok(PRODUCER, "ha.get_entity_state", {"entity_id": f"light.{NONCE}"})\n'
                                  'ok(CONSUMER, "ha.registry", {})\nok(PRODUCER, "state.keys", {})\n')
        self.assertEqual(calls, [(1, "ha.get_entity_state", {"entity_id": "light.e2e"})])


SCOPED = "e2e_scoped"
CLOSE = "/api/services/cover/close_cover"


class ScopedCallAgainstFakeHATests(TestCase):
    """A scoped (@pick) ``ha.call`` through the broker against the fake: the
    policy reads what a target reaches from HA's entity registry
    (``config/entity_registry/list_for_display``), so a fake that doesn't
    answer it refuses every scoped call as ``indirect_target`` (#610)."""

    def setUp(self):
        from broker import services

        reset_broker()
        self.addCleanup(reset_broker)
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        hub_ha.clear()
        self.addCleanup(hub_ha.clear)
        self.fake = FakeHA().__enter__()
        self.addCleanup(self.fake.__exit__, None, None, None)
        HAInstance.objects.create(id="ha", name="Home Assistant", url=self.fake.url, is_default=True)
        vault.set_secret(hub_ha.VAULT_OWNER, hub_ha.token_name("ha"), fake_ha.TOKEN)
        fake_ha.calls.clear()
        self.addCleanup(fake_ha.calls.clear)
        grants = list(variants.SCOPED_PERMISSIONS)
        self.app = make_install(SCOPED, manifest=manifest(id=SCOPED, permissions=grants), grants=[])
        # Manage -> Home Assistant -> Save, with cover.garage chosen (as capabilities_test.py does).
        services.save_ha_access(SCOPED, picks={"pick:cover.*": ["cover.garage"]}, by="test")

    def close(self, entity_id):
        limiter.reset()
        resp = self.client.post("/_broker/rpc/ha.call_service",
                                json.dumps({"domain": "cover", "service": "close_cover", "entity_id": entity_id}),
                                content_type="application/json", SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(self.app))
        return resp.json()

    def sent(self):
        return [c["body"] for c in fake_ha.calls if c["path"] == CLOSE]

    def test_the_picked_cover_is_closed(self):
        body = self.close("cover.garage")
        self.assertTrue(body.get("ok"), body)
        self.assertEqual([b.get("entity_id") for b in self.sent()], ["cover.garage"])

    def test_a_cover_that_wasnt_picked_is_refused_and_never_reaches_ha(self):
        body = self.close("cover.shed")
        self.assertFalse(body.get("ok"), body)
        self.assertEqual((body["error"]["code"], body["error"].get("reason")), ("forbidden", "out_of_scope"))
        self.assertEqual(self.sent(), [])

    def test_control_without_the_registry_answer_the_picked_cover_is_refused(self):
        # The fake before #610: list_for_display answered with nothing.
        from unittest import mock

        with mock.patch.dict(fake_ha.WS_RESULTS):
            del fake_ha.WS_RESULTS["config/entity_registry/list_for_display"]
            body = self.close("cover.garage")
        self.assertEqual(body["error"].get("reason"), "indirect_target", body)
        self.assertEqual(self.sent(), [])

    def test_the_registry_answer_is_what_the_policy_reads(self):
        from broker import ha_policy

        reader = ha_policy.Reader("ha")
        for entry in fake_ha.registry():
            self.assertEqual(reader.platform(entry["entity_id"]), entry["platform"])


class FakeAnswersTheHubsCommandsTests(TestCase):
    """Every websocket command the broker and Settings send HA is answered by
    the fake over its websocket, through the SDK client the hub uses (a
    command the fake doesn't know is answered with None, which a caller reads
    as "HA couldn't say"). The commands are read from the source, so a new one
    is covered as soon as it's written."""

    COMMAND = re.compile(r'ws_commands\(\s*\{\s*"type"\s*:\s*"([^"]+)"')
    ROOTS = ("broker", "hub_settings")

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        vault.set_provider(vault.StaticKeyProvider(("k1", b"\x07" * 32)))
        self.addCleanup(vault.set_provider, None)
        hub_ha.clear()
        self.addCleanup(hub_ha.clear)
        fake = FakeHA().__enter__()
        self.addCleanup(fake.__exit__, None, None, None)
        HAInstance.objects.create(id="ha", name="Home Assistant", url=fake.url, is_default=True)
        vault.set_secret(hub_ha.VAULT_OWNER, hub_ha.token_name("ha"), fake_ha.TOKEN)

    def commands(self):
        base = E2E.parents[1]
        found = set()
        for root in self.ROOTS:
            for path in (base / root).rglob("*.py"):
                if "tests" in path.parts or path.name.startswith("test_"):
                    continue
                found |= set(self.COMMAND.findall(path.read_text(encoding="utf-8")))
        return found

    def unanswered(self):
        from bdh_sdk import ha

        commands = sorted(self.commands())
        replies = ha.ws_commands(*({"type": c} for c in commands), instance="ha")
        return [c for c, r in zip(commands, replies or [None] * len(commands)) if r is None]

    def test_the_scan_finds_what_the_hub_sends(self):
        self.assertLessEqual({"config/entity_registry/list_for_display", "get_services"}, self.commands())

    def test_every_command_gets_a_reply_over_the_websocket(self):
        self.assertEqual(self.unanswered(), [])

    def test_the_replies_are_what_the_callers_read(self):
        from bdh_sdk import ha

        display, services_ = ha.ws_commands({"type": "config/entity_registry/list_for_display"},
                                            {"type": "get_services"}, instance="ha")
        self.assertIn("cover.garage", {e["ei"] for e in display["entities"]})
        self.assertIn("close_cover", services_["cover"])

    def test_control_a_command_the_fake_doesnt_know_is_caught(self):
        from unittest import mock

        with mock.patch.dict(fake_ha.WS_RESULTS):
            del fake_ha.WS_RESULTS["get_services"]
            self.assertEqual(self.unanswered(), ["get_services"])

    def test_the_display_registry_has_reals_shape(self):
        # homeassistant/components/config/entity_registry.py websocket_list_entities_for_display
        out = fake_ha.list_for_display()
        self.assertEqual(set(out), {"entity_categories", "entities"})
        for e in out["entities"]:
            self.assertLessEqual({"ei", "pl"}, set(e))
            self.assertLessEqual(set(e), {"ei", "pl", "ai", "lb", "di", "ic", "tk", "ec", "hb", "en", "dp", "np"})
        self.assertEqual({e["ei"] for e in out["entities"]}, set(fake_ha.STATES))
        garage = next(e for e in out["entities"] if e["ei"] == "cover.garage")
        self.assertEqual((garage["pl"], garage["di"], garage["en"]), ("ratgdo", "dev-garage", "Garage door"))
