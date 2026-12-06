"""Onboard the fixture HA (owner user) and print a long-lived access token.

Runs inside the fixture's own container (``docker exec -i hatha python -
<url>``), whose Python has aiohttp for the websocket API."""
import asyncio, json, sys, time, urllib.parse, urllib.request

URL = sys.argv[1]
CID = "http://hat-fixture/"


def req(path, data=None, form=False, token=None):
    body, headers = None, {}
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    with urllib.request.urlopen(urllib.request.Request(URL + path, body, headers), timeout=10) as r:
        return json.loads(r.read() or b"null")


for _ in range(180):
    try:
        steps = req("/api/onboarding")
        break
    except Exception:
        time.sleep(2)
else:
    sys.exit("HA didn't come up")
code = req("/api/onboarding/users", {"client_id": CID, "name": "fixture", "username": "fixture",
                                      "password": "fixture-only-pw", "language": "en"})["auth_code"]
tok = req("/auth/token", {"grant_type": "authorization_code", "code": code, "client_id": CID}, form=True)

# A long-lived access token (HA's auth/long_lived_access_token over the
# websocket API), so a test run never outlives its token whatever its
# length. The onboarding token above lasts 30 minutes.
LIFESPAN_DAYS = 30


async def long_lived(access):
    import aiohttp  # in the Home Assistant image this runs in

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(URL + "/api/websocket", timeout=30) as ws:
            if (await ws.receive_json()).get("type") != "auth_required":
                sys.exit("fixture websocket: unexpected greeting")
            await ws.send_json({"type": "auth", "access_token": access})
            got = await ws.receive_json()
            if got.get("type") != "auth_ok":
                sys.exit(f"fixture websocket auth failed: {got.get('type')}")
            await ws.send_json({"id": 1, "type": "auth/long_lived_access_token",
                                "client_name": "bdh-ha-fixture", "lifespan": LIFESPAN_DAYS})
            got = await ws.receive_json()
            if not got.get("success") or not isinstance(got.get("result"), str):
                sys.exit("fixture: no long-lived token")
            return got["result"]


print(asyncio.run(long_lived(tok["access_token"])))
