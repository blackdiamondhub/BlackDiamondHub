"""A fake Home Assistant for capabilities_test.py, on 127.0.0.1:8123.

Serves the REST and websocket calls bdh_sdk.ha makes, and records every one
so tests can assert what reached HA (GET /_calls, POST /_reset).
"""
import json
import sys

from aiohttp import WSMsgType, web

TOKEN = "fake-ha-token"
DEVICES = [{"id": "dev-kitchen", "name": "Kitchen light", "name_by_user": None,
            "manufacturer": "e2e", "model": "bulb"},
           {"id": "dev-safe", "name": "Safe", "name_by_user": None, "manufacturer": "e2e", "model": "lock"},
           {"id": "dev-garage", "name": "Garage door", "name_by_user": None, "manufacturer": "e2e",
            "model": "opener"}]
ENTITIES = [
    {"entity_id": "light.kitchen", "device_id": "dev-kitchen", "platform": "hue", "name": None,
     "original_name": "Kitchen", "translation_key": None, "disabled_by": None},
    {"entity_id": "light.porch", "device_id": None, "platform": "hue", "name": None,
     "original_name": "Porch", "translation_key": None, "disabled_by": None},
    {"entity_id": "lock.safe", "device_id": "dev-safe", "platform": "august", "name": None,
     "original_name": "Safe", "translation_key": None, "disabled_by": None},
    # No Sonos on the CI LAN (and the hub never lists a Sonos HA alone knows): an HA player that announces.
    {"entity_id": "media_player.lounge", "device_id": None, "platform": "cast", "name": None,
     "original_name": "Lounge", "translation_key": None, "disabled_by": None, "unique_id": "e2e-lounge"},
    # A TTS engine is an entity in real HA (tts.google_translate_en_com, tts.piper); ha.get_tts checks it is.
    {"entity_id": "tts.e2e", "device_id": None, "platform": "google_translate", "name": None,
     "original_name": "E2E speech", "translation_key": None, "disabled_by": None},
    # Doors for scoped (@pick) calls: e2e_scoped may close the one it picked (cover.garage), not the other.
    {"entity_id": "cover.garage", "device_id": "dev-garage", "platform": "ratgdo", "name": None,
     "original_name": "Garage door", "translation_key": None, "disabled_by": None},
    {"entity_id": "cover.shed", "device_id": None, "platform": "ratgdo", "name": None,
     "original_name": "Shed door", "translation_key": None, "disabled_by": None},
]
# What an entity with a state but no ENTITIES row is registered as (see registry()).
DEFAULT_PLATFORM = "e2e"
STATES = {
    "light.kitchen": {"state": "off", "attributes": {"friendly_name": "Kitchen"}},
    "light.porch": {"state": "on", "attributes": {"friendly_name": "Porch"}},
    "lock.safe": {"state": "locked", "attributes": {"friendly_name": "Safe"}},
    "media_player.lounge": {"state": "idle", "attributes": {"friendly_name": "Lounge",
                                                            "supported_features": 512 | 1048576}},
    # Its state is when it last spoke (or "unknown"), as in real HA.
    "tts.e2e": {"state": "unknown", "attributes": {"friendly_name": "E2E speech"}},
    "cover.garage": {"state": "open", "attributes": {"friendly_name": "Garage door", "device_class": "garage",
                                                     "supported_features": 3}},
    "cover.shed": {"state": "open", "attributes": {"friendly_name": "Shed door", "device_class": "door",
                                                   "supported_features": 3}},
}
# get_services, per domain of a seeded state (only the ones the tests use; HA has more).
SERVICES = {
    "light": ["turn_on", "turn_off", "toggle"],
    "lock": ["lock", "unlock", "open"],
    "cover": ["open_cover", "close_cover", "stop_cover", "toggle", "set_cover_position"],
    "media_player": ["play_media", "media_play", "media_pause", "volume_set", "join", "unjoin"],
    "tts": ["speak", "clear_cache"],
}
AUDIO = b"ID3\x03\x00\x00\x00\x00\x00\x00fake-tts-audio"

calls = []


def state(eid):
    return {"entity_id": eid, **STATES[eid], "last_changed": "2026-01-01T00:00:00+00:00"}


@web.middleware
async def record(request, handler):
    if request.path.startswith("/_"):
        return await handler(request)
    if request.path != "/api/websocket":
        body = None
        if request.content_type == "application/json" and request.can_read_body:
            raw = await request.text()
            body = json.loads(raw) if raw.strip() else None
        calls.append({"method": request.method, "path": request.path, "body": body})
        if request.headers.get("Authorization") != f"Bearer {TOKEN}" and not request.path.startswith("/api/tts_proxy"):
            return web.json_response({"message": "unauthorized"}, status=401)
    return await handler(request)


async def states(request):
    return web.json_response([state(e) for e in STATES])


async def one_state(request):
    eid = request.match_info["eid"]
    if eid not in STATES:
        return web.json_response({"message": "Entity not found."}, status=404)
    return web.json_response(state(eid))


async def service(request):
    return web.json_response([])


async def upload(request):
    form = await request.post()
    target = form.get("media_content_id", "")
    name = form["file"].filename if "file" in form else "file"
    calls[-1]["body"] = {"media_content_id": target, "filename": name}
    return web.json_response({"media_content_id": f"{target}/{name}"})


async def tts_get_url(request):
    return web.json_response({"path": "/api/tts_proxy/e2e.mp3", "url": "http://ha.invalid/api/tts_proxy/e2e.mp3"})


async def tts_audio(request):
    return web.Response(body=AUDIO, content_type="audio/mpeg")


def registry():
    """The entity registry: ENTITIES, plus a row on DEFAULT_PLATFORM for every
    seeded state ENTITIES doesn't list. A test seeds a device or platform by
    adding an ENTITIES row."""
    rows = [dict(e) for e in ENTITIES]
    listed = {e["entity_id"] for e in rows}
    for eid, st in STATES.items():
        if eid not in listed:
            rows.append({"entity_id": eid, "device_id": None, "platform": DEFAULT_PLATFORM, "name": None,
                         "original_name": st.get("attributes", {}).get("friendly_name"),
                         "translation_key": None, "disabled_by": None})
    return rows


ENTITY_CATEGORIES = {"0": "config", "1": "diagnostic"}  # er.ENTITY_CATEGORY_INDEX_TO_VALUE


def for_display(entry):
    """``RegistryEntry._as_display_dict`` (homeassistant/helpers/entity_registry.py):
    ``ei`` and ``pl`` always; ``ai``, ``di``, ``ic``, ``tk`` when set; ``lb``
    (labels, a list); ``ec``, ``hb``, ``en`` when there is one."""
    out = {"ei": entry["entity_id"], "pl": entry["platform"]}
    for key, attr in (("ai", "area_id"), ("lb", "labels"), ("di", "device_id"), ("ic", "icon"),
                      ("tk", "translation_key")):
        value = entry.get(attr, [] if attr == "labels" else None)
        if value is not None:
            out[key] = list(value) if attr == "labels" else value
    category = entry.get("entity_category")
    if category is not None:
        out["ec"] = {v: int(k) for k, v in ENTITY_CATEGORIES.items()}[category]
    if entry.get("hidden_by") is not None:
        out["hb"] = True
    name = entry.get("name") or entry.get("original_name")
    if name:
        out["en"] = name
    return out


def list_for_display():
    """``config/entity_registry/list_for_display``: enabled entries only, as HA sends them."""
    return {"entity_categories": ENTITY_CATEGORIES,
            "entities": [for_display(e) for e in registry() if e.get("disabled_by") is None]}


def services():
    return {d: {s: {} for s in SERVICES[d]} for d in sorted({e.split(".", 1)[0] for e in STATES}) if d in SERVICES}


WS_RESULTS = {
    "config/entity_registry/list": registry,
    "config/entity_registry/list_for_display": list_for_display,
    "config/device_registry/list": lambda: DEVICES,
    "get_config": lambda: {"unit_system": {"temperature": "°C", "length": "km"}, "time_zone": "UTC"},
    "get_services": services,
}


async def websocket(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_json({"type": "auth_required", "ha_version": "2026.1.0"})
    auth = await ws.receive_json()
    if auth.get("access_token") != TOKEN:
        await ws.send_json({"type": "auth_invalid", "message": "bad token"})
        await ws.close()
        return ws
    await ws.send_json({"type": "auth_ok", "ha_version": "2026.1.0"})
    async for msg in ws:
        if msg.type != WSMsgType.TEXT:
            break
        data = json.loads(msg.data)
        kind = data.get("type")
        calls.append({"method": "WS", "path": kind, "body": data})
        if kind == "ping":
            await ws.send_json({"id": data.get("id"), "type": "pong"})
        elif kind == "get_states":
            await ws.send_json({"id": data.get("id"), "type": "result", "success": True,
                                "result": [state(e) for e in STATES]})
        else:
            answer = WS_RESULTS.get(kind)
            await ws.send_json({"id": data.get("id"), "type": "result", "success": True,
                                "result": answer() if answer else None})
    return ws


async def get_calls(request):
    return web.json_response(calls)


async def reset(request):
    calls.clear()
    return web.json_response({"ok": True})


def app():
    a = web.Application(middlewares=[record])
    a.add_routes([
        web.get("/api/", lambda r: web.json_response({"message": "API running."})),
        web.get("/api/states", states),
        web.get("/api/states/{eid}", one_state),
        web.post("/api/services/{domain}/{service}", service),
        web.post("/api/media_source/local_source/upload", upload),
        web.post("/api/tts_get_url", tts_get_url),
        web.get("/api/tts_proxy/{name}", tts_audio),
        web.get("/api/websocket", websocket),
        web.get("/_calls", get_calls),
        web.post("/_reset", reset),
    ])
    return a


if __name__ == "__main__":
    web.run_app(app(), host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8123, print=None)
