"""Onboard the fixture HA (owner user) and print an access token."""
import json, sys, time, urllib.parse, urllib.request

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
print(tok["access_token"])