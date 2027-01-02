"""No broker op answers an app with a 500 for a request it can make.

A 500 means the hub broke, not that the app asked for something wrong: a
valid grant set plus an empty, a minimal or a badly typed payload must get a
JSON answer (the result, or a typed refusal), for every op in the registry.
This caught ``hub.brand``, which returned file paths ``JsonResponse`` couldn't
encode, so every call to it was a 500.

Home Assistant, the supervisor and anything else across the network are
unreachable here (every new connection is refused), as on a hub whose
neighbours are down: that too must be a typed answer, not a 500.
"""
import json
import socket
from unittest import mock

from django.test import TestCase

from broker import rpc as ops
from broker.ratelimit import limiter

from .base import auth, make_install, manifest, reset_broker

EVERY_GRANT = [
    "ha.read:*", "ha.call:light.turn_on@pick:light.*", "ha.call:light.turn_off", "alerts", "speakers",
    "media", "displays.read", "stays.read", "tools", "assistant.control", "notify.phone",
    "appliances.report", "prefs.read", "events.subscribe:#", "events.publish:cams/#", "unifi.route:tvs",
]

# A plausible request for each op, beyond the empty one every op gets.
MINIMAL = {
    "settings.get": {"key": "grid"},
    "state.get": {"key": "k"},
    "state.set": {"key": "k", "value": 1},
    "state.delete": {"key": "k"},
    "secrets.get": {"name": "k"},
    "secrets.get_record": {"name": "k"},
    "secrets.set": {"name": "k", "value": "v"},
    "secrets.delete": {"name": "k"},
    "alerts.push": {"title": "t", "message": "m"},
    "alerts.dismiss": {"key": "k"},
    "events.publish": {"topic": "cams/x", "data": {}},
    "events.subscribe": {"pattern": "cams/#"},
    "ha.get_entity_state": {"entity_id": "light.kitchen"},
    "ha.get_entity_states": {"entity_ids": ["light.kitchen"]},
    "ha.get_history": {"entity_id": "light.kitchen", "hours": 1},
    "ha.call_service": {"domain": "light", "service": "turn_on", "entity_id": "light.kitchen"},
    "ha.upload_media": {"filename": "a.mp3", "data": "AA=="},
    "ha.get_tts": {"message": "hi"},
    "ha.get_static": {"path": "/local/x.png"},
    "ha.targets": {"domain": "light", "service": "turn_on"},
    "speakers.announce": {"message": "hi"},
    "speakers.play": {"url": "http://x/a.mp3"},
    "speakers.tts": {"message": "hi"},
    "assistant.set": {"enabled": True},
    "notify.phone": {"title": "t", "message": "m"},
    "appliances.report": {"appliances": []},
    "lifecycle.hold": {"seconds": 60},
    "lifecycle.wake_at": {"at": "2030-01-01T00:00:00Z"},
    "network_routes.status": {"route": "tvs"},
    "network_routes.set": {"route": "tvs", "tv": "office", "on": True, "ticket": "x", "request_id": "r1"},
}

# The same keys with the wrong types: a typed refusal, never a crash.
JUNK = {
    "key": ["x"], "name": 5, "title": {}, "message": [], "topic": 7, "pattern": None, "data": "x",
    "entity_id": 5, "entity_ids": "light.kitchen", "hours": "x", "domain": [], "service": {},
    "filename": 3, "path": [], "url": 4, "enabled": "yes", "appliances": {}, "seconds": "x", "at": 12,
    "instance": [], "target": "x", "service_data": [], "rev": "x", "cred_rev": 5, "respect_quiet_hours": "yes",
    "route": 5, "tv": [], "on": "yes", "ticket": 3,
}


def refuse_connections(self, *args, **kwargs):
    raise ConnectionRefusedError("no network in this test")


class NoOpAnswers500Tests(TestCase):
    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        self.client.raise_request_exception = False  # a crash is a 500 response, as on the hub
        patcher = mock.patch.object(socket.socket, "connect", refuse_connections)
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, app_id, grants):
        return make_install(app_id, manifest=manifest(id=app_id, permissions=list(grants)), grants=list(grants))

    def problems(self, install):
        """Every (op, payload kind, what went wrong) where the hub broke: the view's catch-all for an
        unexpected exception (it logs ``broker op ... failed``), a crash past the view, or an answer
        that isn't the broker's JSON. A typed error is an answer, even with a 5xx status: ``ha_error``
        (Home Assistant failed or isn't set up), ``unavailable``, a secret store that's down."""
        from broker import views

        found = []
        for op in sorted(ops.OPS):
            for kind, payload in (("empty", {}), ("minimal", MINIMAL.get(op, {})), ("junk", JUNK)):
                limiter.reset()
                with mock.patch.object(views.log, "exception") as caught:
                    try:
                        resp = self.client.post(f"/_broker/rpc/{op}", json.dumps(payload),
                                                content_type="application/json", SERVER_PORT="8099",
                                                HTTP_AUTHORIZATION=auth(install))
                    except Exception as exc:
                        found.append((op, kind, f"crash {type(exc).__name__}"))
                        continue
                try:
                    body = json.loads(resp.content)
                    shaped = isinstance(body, dict) and isinstance(body.get("ok"), bool)
                except ValueError:
                    shaped = False
                if caught.called:
                    found.append((op, kind, f"unexpected exception, {resp.status_code}"))
                elif not shaped:
                    found.append((op, kind, f"not JSON, {resp.status_code}"))
        return found
    def test_every_op_with_every_grant(self):
        self.assertEqual(self.problems(self.install("full", EVERY_GRANT)), [])

    def test_every_op_with_no_grant(self):
        self.assertEqual(self.problems(self.install("bare", [])), [])

    def test_hub_brand_is_name_and_subtitle(self):
        # Not the monogram file paths: JSON can't carry them, and they mean nothing in an app's container.
        resp = self.client.post("/_broker/rpc/hub.brand", "{}", content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(self.install("full", EVERY_GRANT)))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(sorted(resp.json()["result"]), ["name", "subtitle"])

    def test_every_op_is_checked(self):
        self.assertLessEqual(set(MINIMAL), set(ops.OPS))  # no stale names in the table

    def test_control_an_op_that_returns_what_json_cant_encode_is_caught(self):
        from pathlib import Path

        old = lambda install, grants, payload: {"name": "Hub", "monogram": Path("/app/x.svg")}  # noqa: E731
        with mock.patch.dict(ops.OPS, {"hub.brand": old}):
            found = self.problems(self.install("full", EVERY_GRANT))
        self.assertEqual({op for op, _, _ in found}, {"hub.brand"})

    def test_control_an_op_that_raises_is_caught(self):
        def boom(install, grants, payload):
            raise KeyError("x")

        with mock.patch.dict(ops.OPS, {"state.keys": boom}):
            found = self.problems(self.install("full", EVERY_GRANT))
        self.assertEqual({op for op, _, _ in found}, {"state.keys"})
