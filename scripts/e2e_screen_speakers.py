"""#597 end to end on builder: wall screens as announcement speakers through the real path.

    DB_NAME=e2e597 DB_HOST=... DB_USER=... DB_PASSWORD=... python scripts/e2e_screen_speakers.py

Run in a container with the hub's Python deps plus Chromium and chromedriver. It migrates a fresh database,
serves the hub with Daphne the way docker/entrypoint.sh does (the web listener on :8000 and the broker on
:8099, on the container's own address, a plain-HTTP LAN origin like a real kiosk's), and drives headless
Chrome pages as wall screens. A shim stands in for BDH Display 1.24: it does the native check-in with the
screen's credential and the page's own cookie, and hands the page the speaker ticket over a port posted to
the top frame (as the app's postWebMessage does). Apps call the ops over the broker port with their own
install tokens.

The server stubs only the speech engine (a fixed MP3, so no Azure or Home Assistant is needed) and the
supervisor's view of which build runs. Exit status 0 means every case passed.
"""
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEECH = os.path.join(HERE, "hub_settings", "speakers", "chimes", "kalimba.mp3")
LOG = os.environ.get("E2E_LOG", "/tmp/e2e597-server.log")
UA = ("Mozilla/5.0 (Linux; Android 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 "
      "BDHDisplay/1.24")
IP = os.environ.get("E2E_IP") or socket.gethostbyname(socket.gethostname())
WEB, BROKER = f"http://{IP}:8000", f"http://{IP}:8099"

# BDH Display 1.24 for the page: audioBusy, and the port it posts to the top frame. Every frame gets the
# WebSocket recorder; only the top frame is offered a port (as the app does).
SHIM = r"""
(function () {
    window.__in = []; window.__out = []; window.__busy = {talk: false, conversation: false}; window.__mute = false;
    var WS = window.WebSocket;
    window.WebSocket = function (url, proto) {
        var ws = proto === undefined ? new WS(url) : new WS(url, proto);
        window.__ws = ws;
        ws.addEventListener('message', function (e) {
            try { window.__in.push(JSON.parse(e.data)); } catch (err) { /* not JSON */ }
        });
        var send = ws.send.bind(ws);
        ws.send = function (data) {
            var m = null;
            try { m = JSON.parse(data); } catch (err) { /* not JSON */ }
            if (m && m.type === 'spoke' && window.__mute) return;
            if (m) window.__out.push(m);
            return send(data);
        };
        return ws;
    };
    window.WebSocket.prototype = WS.prototype;
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(function (k) { window.WebSocket[k] = WS[k]; });
    if (window.top !== window) return;
    window.BDHDisplay = {
        screenId: function () {}, assistantEnabled: function () {}, listenHold: function () { return true; },
        info: function () { return '{}'; },
        audioBusy: function () { return JSON.stringify(window.__busy); },
    };
    window.__offer = function () {
        var ch = new MessageChannel();
        window.__app = ch.port1;
        window.__bridge = [];
        ch.port1.onmessage = function (e) { window.__bridge.push(JSON.parse(e.data)); };
        window.postMessage('bdh-wall:v1', '*', [ch.port2]);
        ch.port1.postMessage(JSON.stringify({t: 'hello', enrolled: true}));
    };
    window.__appSay = function (m) { window.__app.postMessage(JSON.stringify(m)); };
})();
"""

RESULTS = []


def say(*a):
    print(*a, flush=True)


def case(name, ok, detail=""):
    RESULTS.append((name, ok))
    say(("PASS " if ok else "FAIL ") + name + (f" ({detail})" if detail and not ok else ""))


# --- the server -------------------------------------------------------------------------------

def supervisor_runs_admitted():
    from unittest import mock

    from broker import remote
    from broker.models import AppInstall

    def live(install, fresh=False):
        row = AppInstall.objects.filter(pk=getattr(install, "pk", install)).first()
        return (row.admitted_image or None) if row is not None else None

    mock.patch.object(remote, "live_image", side_effect=live).start()
    mock.patch.object(remote, "running_image", side_effect=lambda install: (
        (AppInstall.objects.get(pk=install.pk).manifest_image or None) if install.is_container else "")).start()


def serve():
    import django
    from unittest import mock

    django.setup()
    with open(SPEECH, "rb") as f:
        speech = f.read()
    mock.patch("bdh_sdk.speakers.ha_tts_audio", return_value=(speech, "audio/mpeg")).start()
    supervisor_runs_admitted()
    from daphne.cli import CommandLineInterface

    CommandLineInterface().run(["-e", "tcp:port=8000:interface=0.0.0.0", "-e", "tcp:port=8099:interface=0.0.0.0",
                                "BlackDiamondHub.asgi:application"])


def start_server():
    env = {**os.environ, "BDH_PROCESS": "web"}
    out = open(LOG, "a")
    proc = subprocess.Popen([sys.executable, __file__, "serve"], cwd=HERE, env=env, stdout=out, stderr=out,
                            start_new_session=True)
    for _ in range(120):
        try:
            urllib.request.urlopen(urllib.request.Request(f"{WEB}/healthz"), timeout=2)
            return proc
        except (urllib.error.URLError, ConnectionError, socket.timeout):
            time.sleep(0.5)
    raise SystemExit("the hub didn't come up; see " + LOG)


def stop_server(proc):
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)


# --- the apps ---------------------------------------------------------------------------------

def rpc(token, op, payload):
    req = urllib.request.Request(f"{BROKER}/_broker/rpc/{op}", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def announce(token, ids, message="The washer is done"):
    payload = {"message": message, "speakers": ids, "detail": True}
    status, body = rpc(token, "speakers.announce", payload)
    if status == 429:  # the broker's per-app rate limit (a real app waits too)
        time.sleep(float(body.get("error", {}).get("retry_after", 5)) + 0.5)
        status, body = rpc(token, "speakers.announce", payload)
    return body.get("result") if status == 200 and body.get("ok") else (status, body)


# --- the screens ------------------------------------------------------------------------------

def browser():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    o = Options()
    for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1080",
                "--autoplay-policy=no-user-gesture-required", f"--user-agent={UA}"):
        o.add_argument(arg)
    o.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    d = webdriver.Chrome(options=o)
    d.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": SHIM})
    return d


def wait(fn, timeout=15, step=0.2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def socket_open(d):
    return wait(lambda: d.execute_script("return !!(window.__ws && window.__ws.readyState === 1)"), 20)


def check_in(d, screen_id, secret):
    """BDH Display's native check-in: the screen's credential plus the WebView's own cookie."""
    c = d.get_cookie("sessionid")
    headers = {"Authorization": f"BDH-Screen {screen_id}:{secret}", "User-Agent": UA,
               "Content-Type": "application/json"}
    if c:
        headers["Cookie"] = f"sessionid={c['value']}"
    req = urllib.request.Request(f"{WEB}/wall-screens/device/check-in/", data=b'{"version": "1.24"}',
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        body = json.loads(r.read())
        cookie = r.headers.get("Set-Cookie") or ""
    m = re.search(r"sessionid=([^;]+)", cookie)
    if m and (not c or c["value"] != m.group(1)):
        d.add_cookie({"name": "sessionid", "value": m.group(1), "path": "/"})  # the WebView's cookie store
    return body.get("speaker") or ""


def claims(d):
    return [m.get("ok") for m in d.execute_script("return window.__in") if m.get("type") == "speaker"]


def hand_ticket(d, ticket):
    n = len(claims(d))
    d.execute_script("window.__offer(); window.__appSay({t: 'speaker', ticket: arguments[0]});", ticket)
    return wait(lambda: claims(d)[n:] and claims(d)[n:][-1] is not None and [claims(d)[-1]], 10)


def page_up(d, path="/"):
    d.get(WEB + path)
    return socket_open(d)


# --- the run ----------------------------------------------------------------------------------

def setup():
    import psycopg

    conn = psycopg.connect(host=os.environ["DB_HOST"], user=os.environ["DB_USER"],
                           password=os.environ["DB_PASSWORD"], dbname="postgres", autocommit=True)
    with conn.cursor() as cur:
        cur.execute(f'DROP DATABASE IF EXISTS "{os.environ["DB_NAME"]}"')
        cur.execute(f'CREATE DATABASE "{os.environ["DB_NAME"]}"')
    conn.close()
    for cmd in (["migrate", "--noinput"], ["collectstatic", "--noinput"]):
        subprocess.run([sys.executable, "manage.py", *cmd], cwd=HERE, check=True, stdout=subprocess.DEVNULL)


def run():
    setup()
    import django

    django.setup()
    from django.contrib.auth import get_user_model

    from broker import grants as g
    from broker.tests.base import make_install
    from broker.tokens import token_for
    from wallscreens import core
    from wallscreens.models import ScreenLease, WallScreen

    get_user_model().objects.create_user("e2e", password="e2e-pw", is_staff=True)
    ann = token_for(make_install("announcements", requested=[g.ALERTS, g.SPEAKERS], upstream="http://127.0.0.1:9212"))
    timers = token_for(make_install("timers", requested=[g.ALERTS, g.SPEAKERS], upstream="http://127.0.0.1:9213"))

    def enrol(name, secret):
        s = WallScreen.objects.create(name=name, secret_hash=core._hash(secret))
        ScreenLease.objects.create(screen=s)
        return s.public_id

    from hub_settings.models import AppSetting

    def display_set(**values):
        for key, value in values.items():
            AppSetting.objects.update_or_create(app_id="display", key=key, defaults={"value": str(value)})

    # The rig has no location, so the hub runs on UTC and the default Dark overnight window
    # (23:00-06:00) would make the results depend on the clock. Off here; the quiet case sets it.
    display_set(night="false")
    server = start_server()
    drivers = []
    try:
        # 1. An admin's kiosk, enrolled while its page is already open (first enrolment: no reload).
        a = browser()
        drivers.append(a)
        a.get(WEB + "/accounts/login/")
        from tests.selenium_helpers import _submit_login
        _submit_login(a, "e2e", "e2e-pw")
        page_up(a)
        great_secret, hall_secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        great = enrol("Great room", great_secret)
        gid = "display:" + great
        status, listed = rpc(ann, "speakers.list", {})
        offline_label = dict(map(tuple, listed["result"])).get(gid) if status == 200 else None
        case("before its page claims, the screen is listed offline", offline_label == "Great room (Wall screen) - offline",
             offline_label)
        ok = hand_ticket(a, check_in(a, great, great_secret))
        case("first enrolment: the open page's claim is accepted without a reload", ok == [True], ok)
        status, listed = rpc(ann, "speakers.list", {})
        label = dict(map(tuple, listed["result"])).get(gid) if status == 200 else None
        case("Announcements lists it as 'Great room (Wall screen)'", label == "Great room (Wall screen)", label)
        status, listed = rpc(timers, "speakers.list", {})
        case("Timers (speaks through alerts) doesn't list it", status == 200 and gid not in dict(map(tuple, listed["result"])),
             listed)
        # A same-origin iframe of a hub page and its socket: no ticket, never a speak.
        a.execute_script("var f = document.createElement('iframe'); f.id = 'e2eframe'; f.src = '/';"
                         "document.body.appendChild(f);")
        wait(lambda: a.execute_script("var f = document.getElementById('e2eframe');"
                                      "return !!(f.contentWindow.__ws && f.contentWindow.__ws.readyState === 1)"), 20)
        got = announce(ann, [gid])
        case("signed-in kiosk: announce -> played", got == {gid: "played"}, got)
        speaks = [m for m in a.execute_script("return window.__in") if m.get("type") == "speak"]
        frame_speaks = a.execute_script("return document.getElementById('e2eframe').contentWindow.__in"
                                        ".filter(function (m) { return m.type === 'speak' || m.type === 'speaker'; })")
        case("the iframe's socket got no speak and made no claim", frame_speaks == [], frame_speaks)
        case("the clip parts are signed same-origin paths",
             bool(speaks) and all(re.match(r"^/speech/clip/[0-9a-f]{64}\.mp3\?exp=\d+&sig=[0-9a-f]{64}$", p["clip"])
                                  for p in speaks[-1]["parts"]), speaks[-1:] if speaks else "no speak")
        # Timers can't reach it even with the id.
        got = announce(timers, [gid])
        case("Timers announcing on the screen id -> unsupported", got == {gid: "unsupported"}, got)

        # 2. An app-origin page (an app's port) presenting the real ticket is refused.
        ticket = check_in(a, great, great_secret)
        a.execute_script("window.__appSay({t: 'speaker', ticket: arguments[0]})", ticket)
        wait(lambda: len(claims(a)) >= 2)
        import asyncio

        import websockets

        async def foreign(origin):
            cookie = a.get_cookie("sessionid")["value"]
            async with websockets.connect(f"ws://{IP}:8000/ws/hub/alerts/", origin=origin,
                                          additional_headers={"Cookie": f"sessionid={cookie}", "User-Agent": UA}) as ws:
                await ws.send(json.dumps({"type": "hello", "kiosk": True, "w": 1920, "h": 1080}))
                await ws.send(json.dumps({"type": "speaker", "ticket": ticket, "audio": 1}))
                for _ in range(10):
                    m = json.loads(await asyncio.wait_for(ws.recv(), 5))
                    if m.get("type") == "speaker":
                        return m.get("ok")
            return None

        try:
            verdict = asyncio.run(foreign(f"http://{IP}:9105"))
        except Exception as exc:  # noqa: BLE001 - a refused socket is a refusal too
            verdict = f"closed: {type(exc).__name__}"
        case("an app-origin socket with the real ticket is refused", verdict is not True, verdict)
        # The kiosk page is still the speaker (an attempt elsewhere doesn't move it).
        got = announce(ann, [gid])
        case("the kiosk still plays after the refused attempt", got == {gid: "played"}, got)

        # 3. Stale replies: an old id replayed, and an answer after the hub gave up.
        old = [m for m in a.execute_script("return window.__in") if m.get("type") == "speak"][-1]["id"]
        a.execute_script("window.__ws.send(JSON.stringify({type: 'spoke', id: arguments[0], result: 'started'}))", old)
        a.execute_script("window.__mute = true")
        got = announce(ann, [gid])
        case("a page that never answers -> failed (timeout)", got == {gid: "failed"}, got)
        late = [m for m in a.execute_script("return window.__in") if m.get("type") == "speak"][-1]["id"]
        a.execute_script("window.__mute = false;"
                         "window.__ws.send(JSON.stringify({type: 'spoke', id: arguments[0], result: 'started'}))", late)
        got = announce(ann, [gid])
        case("after a replayed and a late reply the next announce plays normally", got == {gid: "played"}, got)

        # 4. Busy (talk-back or a conversation in the app): not played, failed.
        a.execute_script("window.__busy = {talk: true, conversation: false}")
        got = announce(ann, [gid])
        case("talk-back on -> failed (busy)", got == {gid: "failed"}, got)
        a.execute_script("window.__busy = {talk: false, conversation: false}")

        # 5. A guest kiosk (enrolled, nobody signed in), and two screens at once.
        b = browser()
        drivers.append(b)
        hall = enrol("Hall", hall_secret)
        hid = "display:" + hall
        page_up(b)
        ok = hand_ticket(b, check_in(b, hall, hall_secret))
        reloaded = False
        if ok != [True]:  # no session before the first check-in: the app's next page load claims
            reloaded = True
            page_up(b)
            ok = hand_ticket(b, check_in(b, hall, hall_secret))
        case("guest kiosk: the claim is accepted" + (" (after the page reload the first check-in causes)"
                                                     if reloaded else ""), ok == [True], ok)
        got = announce(ann, [gid, hid])
        case("two screens at once -> both played", got == {gid: "played", hid: "played"}, got)

        # 6. The hub restarts (a deploy): the pages reconnect, claim again with their tickets and play.
        stop_server(server)
        server = start_server()
        for d in (a, b):
            n = len(claims(d))
            wait(lambda: len(claims(d)) > n and claims(d)[-1], 60)
        got = announce(ann, [gid, hid])
        case("after a hub restart both pages reclaim and play", got == {gid: "played", hid: "played"}, got)

        # 7. Quiet and volume 0, changed while running (the settings cache lives 30 s): nothing is sent.
        from datetime import datetime, timedelta, timezone

        def speaks_now(d):
            return len([m for m in d.execute_script("return window.__in") if m.get("type") == "speak"])

        now = datetime.now(timezone.utc)
        before = speaks_now(a)
        display_set(night="true", night_from=(now - timedelta(hours=1)).strftime("%H:%M"),
                    night_until=(now + timedelta(hours=1)).strftime("%H:%M"))
        time.sleep(32)
        got = announce(ann, [gid])
        case("inside Dark overnight -> quiet, and no speak reaches the page",
             got == {gid: "quiet"} and speaks_now(a) == before, (got, speaks_now(a) - before))
        display_set(night="false", chime_volume="0")
        time.sleep(32)
        got = announce(ann, [gid])
        case("Pop-up chime volume 0 -> unsupported, and no speak reaches the page",
             got == {gid: "unsupported"} and speaks_now(a) == before, (got, speaks_now(a) - before))
        display_set(chime_volume="60")
        time.sleep(32)
        got = announce(ann, [gid])
        case("volume back up -> played", got == {gid: "played"}, got)

        # 8. Nothing logs a clip signature.
        console = []
        for d in drivers:
            console += [e.get("message", "") for e in d.get_log("browser")]
        with open(LOG) as f:
            server_log = f.read()
        leaks = [line for line in console + server_log.splitlines() if "sig=" in line]
        case("no 'sig=' in the server log or the pages' consoles", not leaks, leaks[:3])
    finally:
        for d in drivers:
            try:
                d.quit()
            except Exception:  # noqa: BLE001
                pass
        stop_server(server)
    failed = [n for n, ok in RESULTS if not ok]
    say(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed" + (": FAILED " + "; ".join(failed) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "BlackDiamondHub.settings")
    os.environ.setdefault("ALLOWED_HOSTS", f"{IP},localhost")
    os.environ.setdefault("DJANGO_SECRET_KEY", "e2e-only")
    sys.path.insert(0, HERE)
    os.chdir(HERE)
    if sys.argv[1:] == ["serve"]:
        serve()
    else:
        sys.exit(run())
