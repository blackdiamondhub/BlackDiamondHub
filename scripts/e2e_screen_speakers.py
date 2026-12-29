"""#597 end to end on builder: wall screens as announcement speakers through the real path.

    DB_NAME=e2e597 DB_HOST=... DB_USER=... DB_PASSWORD=... python scripts/e2e_screen_speakers.py

Run in a container with the hub's Python deps plus Chromium and chromedriver. DB_NAME is only a prefix: the
run creates its own database "<DB_NAME>_<random>", refuses to go on if that name exists, and drops only that
database at the end (E2E_KEEP_DB=1 keeps it). It serves the hub with Daphne the way docker/entrypoint.sh does
(the web listener on :8000 and the broker on :8099, on the container's own address, a plain-HTTP LAN origin
like a real kiosk's), and drives headless Chrome pages as wall screens.

KioskApp stands in for BDH Display 1.24's native side and makes the same HTTP calls it does
(RemoteSignin.java): set-up (device/enrol with the page's code and CSRF token), check-in on every page load
(the screen's credential and the WebView's own cookies; Set-Cookie goes back into the browser's jar) and
redemption of a sign-in grant (device/redeem). It talks to the page over a port posted to the top frame,
as the app's postWebMessage does: hello, enrolled/result, checkedIn and the speaker ticket. Screens are
set up, signed out and signed in through the hub's own endpoints, never by writing rows. Apps call the
ops over the broker port with their own install tokens.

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
    window.__doc = Math.random().toString(36).slice(2);  // this document (the app's page fence)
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
    window.__bridge = [];
    window.__offer = function (enrolled) {
        var ch = new MessageChannel();
        window.__app = ch.port1;
        ch.port1.onmessage = function (e) { window.__bridge.push(JSON.parse(e.data)); };
        window.postMessage('bdh-wall:v1', '*', [ch.port2]);
        ch.port1.postMessage(JSON.stringify({t: 'hello', enrolled: !!enrolled}));
    };
    window.__take = function () { var b = window.__bridge; window.__bridge = []; return b; };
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


def announce(token, ids, message="The washer is done", respect=False):
    payload = {"message": message, "speakers": ids, "detail": True}
    if respect:
        payload["respect_quiet_hours"] = True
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


def claims(d):
    return [m.get("ok") for m in d.execute_script("return window.__in") if m.get("type") == "speaker"]


def doc(d):
    return d.execute_script("return window.__doc || null")


class KioskApp:
    """BDH Display 1.24's native side for one browser (RemoteSignin + MainActivity's wall bridge). Its cookie
    jar is the browser's: every call sends the page's cookies and installs the Set-Cookie it gets back."""

    def __init__(self, d):
        self.d = d
        self.id = self.secret = self.csrf = None
        self.ticket = None
        self.tickets = []
        self.page = None  # the document the port was handed to (the app's fence)

    def jar(self):
        return "; ".join(f"{c['name']}={c['value']}" for c in self.d.get_cookies())

    def install(self, headers):
        for value in headers.get_all("Set-Cookie") or []:
            m = re.match(r"\s*([^=;\s]+)=([^;]*)", value)
            if not m:
                continue
            name, val = m.groups()
            gone = val in ("", '""') or re.search(r"(?i)max-age=0\b|expires=thu, 01 jan 1970", value)
            self.d.delete_cookie(name)
            if not gone:
                self.d.add_cookie({"name": name, "value": val, "path": "/"})

    def post(self, path, body, auth=False, csrf=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json", "Referer": WEB + "/",
                   "User-Agent": "BDHDisplay/1.24"}
        jar = self.jar()
        if jar:
            headers["Cookie"] = jar
        if auth:
            headers["Authorization"] = f"BDH-Screen {self.id}:{self.secret}"
        if csrf:
            headers["X-CSRFToken"] = csrf
        req = urllib.request.Request(WEB + path, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                status, raw, h = r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            status, raw, h = e.code, e.read(), e.headers
        self.install(h)
        try:
            return status, json.loads(raw or b"{}")
        except ValueError:
            return status, {}

    def alive(self):
        return self.page is not None and doc(self.d) == self.page

    def say(self, msg):
        self.d.execute_script("window.__appSay(arguments[0])", msg)

    def loaded(self):
        """A top-frame hub page finished loading: hand it the port, then check in (if set up)."""
        socket_open(self.d)
        self.page = doc(self.d)
        self.d.execute_script("window.__offer(arguments[0])", self.id is not None)
        if self.id is not None:
            self.check_in_for_page()

    def check_in(self):
        before = self.d.get_cookie("sessionid")
        status, body = self.post("/wall-screens/device/check-in/", {"version": "1.24"}, auth=True)
        if status == 401:
            self.id = self.secret = None
            return None, False
        self.csrf = body.get("csrf")
        after = self.d.get_cookie("sessionid")
        changed = (before or {}).get("value") != (after or {}).get("value")
        return (body.get("speaker") or None) if status == 200 else None, changed

    def check_in_for_page(self):
        ticket, changed = self.check_in()
        if not self.alive():
            return None
        if changed:
            self.say({"t": "checkedIn"})
        if ticket:
            self.ticket = ticket
            self.tickets.append(ticket)
            self.say({"t": "speaker", "ticket": ticket})
        return ticket

    def pump(self, want, timeout=20, before_check_in=None):
        """Answer the page's port messages until one of type ``want`` was handled; returns the page's result."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for m in self.d.execute_script("return window.__take()") or []:
                if m.get("t") == "enrol":
                    self.secret = secrets.token_urlsafe(32)
                    status, body = self.post("/wall-screens/device/enrol/", {
                        "code": m.get("code"), "secret": self.secret, "version": "1.24"}, csrf=m.get("csrf"))
                    ok = status == 200 and body.get("ok") is True
                    self.id = body.get("id") if ok else None
                    result = {"ok": ok, "name": body.get("name")} if ok else {"ok": False, "error": body.get("error")}
                    self.say({"t": "enrolled", "r": result})
                elif m.get("t") == "redeem":
                    if not self.csrf:
                        self.check_in()
                    status, body = self.post("/wall-screens/device/redeem/", {"grant": m.get("grant")}, auth=True,
                                             csrf=self.csrf)
                    if status == 403:  # a stale CSRF token: check in once more, as the app does
                        self.check_in()
                        status, body = self.post("/wall-screens/device/redeem/", {"grant": m.get("grant")},
                                                 auth=True, csrf=self.csrf)
                    ok = status == 200 and body.get("ok") is True
                    self.csrf = None
                    result = ({"ok": True, "name": body.get("name"), "reason": body.get("reason")} if ok
                              else {"ok": False, "error": body.get("error") or f"http {status}"})
                    if self.alive():
                        self.say({"t": "result", "r": result})
                else:
                    continue
                if ok:
                    if before_check_in:
                        before_check_in()
                    if self.alive():
                        self.check_in_for_page()
                if m.get("t") == want:
                    return result
            time.sleep(0.2)
        return None


def claim_settles(d, n, timeout=15):
    """The hub's answer to the next claim after the first ``n``: True, False or None (no answer)."""
    # A refusal can be followed by an acceptance (checkedIn: the socket reconnects and claims again), so
    # wait for an acceptance; failing that, the last answer.
    wait(lambda: claims(d)[n:] and claims(d)[-1] is True, timeout)
    return claims(d)[-1] if claims(d)[n:] else None


def page_up(d, app, path="/"):
    d.get(WEB + path)
    socket_open(d)
    app.loaded()


def staff_post(d, path, data=None):
    """An admin's page posting to a Settings endpoint (its session cookie and CSRF token)."""
    return d.execute_async_script("""
        var done = arguments[arguments.length - 1];
        var input = document.querySelector('input[name=csrfmiddlewaretoken]');
        fetch(arguments[0], {method: 'POST', credentials: 'same-origin',
              headers: {'X-CSRFToken': input ? input.value : ''}, body: new URLSearchParams(arguments[1] || {})})
          .then(function (r) { return r.json().then(function (j) { j._status = r.status; done(j); }); })
          .catch(function (e) { done({_error: String(e)}); });
    """, path, data or {})


def enrol_from_page(d, app, name, before_check_in=None):
    """Settings -> Wall screens -> Set up, on the screen itself: the page gets a code from the hub and hands it
    to the app (BDHWallScreen.enrol), the app posts device/enrol and then checks in for the same page."""
    from django.urls import reverse

    d.execute_async_script("""
        var done = arguments[arguments.length - 1];
        var input = document.querySelector('input[name=csrfmiddlewaretoken]');
        var csrf = input ? input.value : '';
        window.__enrolled = null;
        fetch(arguments[0], {method: 'POST', credentials: 'same-origin', headers: {'X-CSRFToken': csrf},
              body: new URLSearchParams({name: arguments[1]})})
          .then(function (r) { return r.json(); })
          .then(function (j) {
              window.BDHWallScreen.enrol(j.code, csrf).then(function (r) { window.__enrolled = r; });
              done(true);
          }).catch(function () { done(false); });
    """, reverse("hub_settings_wallscreens_enrol"), name)
    app.pump("enrol", before_check_in=before_check_in)
    return wait(lambda: d.execute_script("return window.__enrolled"), 10)


# --- the run ----------------------------------------------------------------------------------

def make_database():
    """A database for this run only. Returns its name; never reuses or drops one this run didn't create."""
    import psycopg

    name = f"{os.environ.get('DB_NAME') or 'e2e597'}_{secrets.token_hex(4)}"
    if not re.fullmatch(r"[a-z0-9_]{1,63}", name):
        raise SystemExit(f"refusing database name {name!r}")
    conn = psycopg.connect(host=os.environ["DB_HOST"], user=os.environ["DB_USER"],
                           password=os.environ["DB_PASSWORD"], dbname="postgres", autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
            if cur.fetchone():
                raise SystemExit(f"database {name} already exists; refusing to reuse it")
            cur.execute(f'CREATE DATABASE "{name}"')  # fails, rather than reuses, if it appeared meanwhile
    finally:
        conn.close()
    return name


def drop_database(name):
    import psycopg

    conn = psycopg.connect(host=os.environ["DB_HOST"], user=os.environ["DB_USER"],
                           password=os.environ["DB_PASSWORD"], dbname="postgres", autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        conn.close()


def setup():
    for cmd in (["migrate", "--noinput"], ["collectstatic", "--noinput"]):
        subprocess.run([sys.executable, "manage.py", *cmd], cwd=HERE, check=True, stdout=subprocess.DEVNULL)


def redact(line):
    """A log line with query strings and long tokens cut out: what the leak check may print."""
    line = re.sub(r"\?[^\s\"']*", "?…", line)
    return re.sub(r"[A-Za-z0-9_\-:.]{40,}", "…", line)[:200]


def run():
    setup()
    import django

    django.setup()
    from django.contrib.auth import get_user_model
    from django.urls import reverse

    from broker import grants as g
    from broker.tests.base import make_install
    from broker.tokens import token_for
    from hub_settings.models import AppSetting
    from wallscreens.models import ScreenLease

    get_user_model().objects.create_user("e2e", password="e2e-pw", is_staff=True)
    ann = token_for(make_install("announcements", requested=[g.ALERTS, g.SPEAKERS], upstream="http://127.0.0.1:9212"))
    timers = token_for(make_install("timers", requested=[g.ALERTS, g.SPEAKERS], upstream="http://127.0.0.1:9213"))

    def display_set(**values):
        for key, value in values.items():
            AppSetting.objects.update_or_create(app_id="display", key=key, defaults={"value": str(value)})

    def listed(token):
        status, body = rpc(token, "speakers.list", {})
        return dict(map(tuple, body["result"])) if status == 200 else {}

    def login(d):
        from tests.selenium_helpers import _submit_login

        d.get(WEB + "/accounts/login/")
        _submit_login(d, "e2e", "e2e-pw")

    # The rig has no location, so the hub runs on UTC and the default Dark overnight window
    # (23:00-06:00) would make the results depend on the clock. Off here; the quiet case sets it.
    display_set(night="false")
    server = start_server()
    drivers = []
    try:
        # 1. First enrolment, no reload: an admin sets up the screen from its own open page; the app's
        #    check-in after set-up hands that same page its ticket and the claim is accepted.
        a = browser()
        drivers.append(a)
        app_a = KioskApp(a)
        login(a)
        page_up(a, app_a, reverse("hub_settings_wallscreens"))
        page = doc(a)
        offline = {}
        n = len(claims(a))
        got = enrol_from_page(a, app_a, "Great room",
                              before_check_in=lambda: offline.update(listed(ann)))
        case("first enrolment through device/enrol -> ok", bool(got) and got.get("ok") is True and app_a.id, got)
        gid = "display:" + (app_a.id or "")
        case("set up but not yet claimed: listed offline", offline.get(gid) == "Great room (Wall screen) - offline",
             offline.get(gid))
        ok = claim_settles(a, n)
        case("first enrolment: the open page's claim is accepted without a reload", ok is True and doc(a) == page,
             (ok, doc(a) == page))
        label = listed(ann).get(gid)
        case("Announcements lists it as 'Great room (Wall screen)'", label == "Great room (Wall screen)", label)
        case("Timers (speaks through alerts) doesn't list it", gid not in listed(timers))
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
        case("the iframe's socket got no speak and made no claim", frame_speaks == [], len(frame_speaks))
        case("the clip parts are signed same-origin paths",
             bool(speaks) and all(re.match(r"^/speech/clip/[0-9a-f]{64}\.mp3\?exp=\d+&sig=[0-9a-f]{64}$", p["clip"])
                                  for p in speaks[-1]["parts"]), "not signed paths" if speaks else "no speak")
        got = announce(timers, [gid])
        case("Timers announcing on the screen id -> unsupported", got == {gid: "unsupported"}, got)

        # 2. An app-origin socket (an app's port) presenting the real ticket is refused.
        ticket = app_a.ticket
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
        # A non-string result (a list, an object, a number, null) is an error, and the socket stays usable.
        import threading

        bad_results = []
        a.execute_script("window.__mute = true")  # the page's own answer never goes; the test's does
        for bad in (["started"], {"r": 1}, 7, None):
            box = {}
            t = threading.Thread(target=lambda: box.update(r=announce(ann, [gid])))
            n_speak = len([m for m in a.execute_script("return window.__in") if m.get("type") == "speak"])
            t.start()
            wait(lambda: len([m for m in a.execute_script("return window.__in") if m.get("type") == "speak"]) > n_speak)
            rid = [m for m in a.execute_script("return window.__in") if m.get("type") == "speak"][-1]["id"]
            a.execute_script("window.__ws.send(JSON.stringify({type: 'spoke', id: arguments[0], result: arguments[1]}))",
                             rid, bad)
            t.join(30)
            bad_results.append(box.get("r"))
        a.execute_script("window.__mute = false")
        case("non-string page results -> failed, quickly", bad_results == [{gid: "failed"}] * 4, bad_results)
        got = announce(ann, [gid])
        case("the same socket plays after the non-string results", got == {gid: "played"} and
             a.execute_script("return window.__ws.readyState") == 1, got)

        # 4. Busy (talk-back or a conversation in the app): not played, failed.
        a.execute_script("window.__busy = {talk: true, conversation: false}")
        got = announce(ann, [gid])
        case("talk-back on -> failed (busy)", got == {gid: "failed"}, got)
        a.execute_script("window.__busy = {talk: false, conversation: false}")

        # 5. Guest check-in: a second screen set up by an admin on it, then signed out from Settings on the
        #    first screen. The page reloads as a guest; the app's check-in gives it a new session (checkedIn:
        #    the socket reconnects with that cookie) and a ticket for it, with no further reload.
        b = browser()
        drivers.append(b)
        app_b = KioskApp(b)
        login(b)
        page_up(b, app_b, reverse("hub_settings_wallscreens"))
        got = enrol_from_page(b, app_b, "Hall")
        case("second screen set up through device/enrol", bool(got) and got.get("ok") is True, got)
        hid = "display:" + (app_b.id or "")
        before = doc(b)
        out = staff_post(a, reverse("hub_settings_wallscreens_sign_out", args=[app_b.id]))
        case("Settings signs the second screen out", out.get("ok") is True, out)
        reloaded = wait(lambda: doc(b) not in (None, before), 20)
        n = len(claims(b)) if reloaded else 0
        app_b.loaded()
        ok = claim_settles(b, n)
        lease = ScreenLease.objects.get(screen__public_id=app_b.id)
        case("guest check-in: the guest page's claim is accepted",
             bool(reloaded) and ok is True and lease.principal_id is None and lease.session_key == "", (
                 bool(reloaded), ok, lease.principal_id))
        guest_ticket = app_b.ticket
        got = announce(ann, [gid, hid])
        case("two screens at once (one guest) -> both played", got == {gid: "played", hid: "played"}, got)

        # 6. Sign-in redemption: Settings signs the guest screen in. The grant reaches its page on the
        #    socket, the app redeems it (device/redeem rotates the session), the page reloads and the app's
        #    check-in gives the new session a fresh ticket. The guest session's ticket is refused now.
        before = doc(b)
        out = staff_post(a, reverse("hub_settings_wallscreens_sign_in", args=[app_b.id]))
        case("Settings sends the sign-in grant", out.get("ok") is True and out.get("state") == "pending", out)
        result = app_b.pump("redeem")
        case("the app redeems the grant through device/redeem", bool(result) and result.get("ok") is True, result)
        # The page reloads into the new session once it has been idle a minute (base.html bdhClock.canReload).
        reloaded = wait(lambda: doc(b) not in (None, before), 90)
        n = len(claims(b)) if reloaded else 0
        app_b.loaded()
        ok = claim_settles(b, n)
        case("after sign-in the new session's fresh ticket is accepted",
             bool(reloaded) and ok is True and app_b.ticket != guest_ticket, (bool(reloaded), ok))
        n = len(claims(b))
        b.execute_script("window.__appSay({t: 'speaker', ticket: arguments[0]})", guest_ticket)
        old_ok = claim_settles(b, n, timeout=5)
        case("the guest session's old ticket is refused on the signed-in page", old_ok is False, old_ok)
        got = announce(ann, [hid])
        case("refused old ticket: the screen is no longer the speaker", got == {hid: "offline"}, got)
        n = len(claims(b))
        b.execute_script("window.__appSay({t: 'speaker', ticket: arguments[0]})", app_b.ticket)
        case("the fresh ticket claims again", claim_settles(b, n) is True)
        got = announce(ann, [gid, hid])
        case("signed in by grant -> both played", got == {gid: "played", hid: "played"}, got)

        # 7. The hub restarts (a deploy): the pages reconnect, claim again with their tickets and play.
        stop_server(server)
        server = start_server()
        for d in (a, b):
            n = len(claims(d))
            wait(lambda: len(claims(d)) > n and claims(d)[-1], 60)
        got = announce(ann, [gid, hid])
        case("after a hub restart both pages reclaim and play", got == {gid: "played", hid: "played"}, got)

        # 8. Quiet and volume 0, changed while running (the settings cache lives 30 s): nothing is sent.
        from datetime import datetime, timedelta, timezone

        def speaks_now(d):
            return len([m for m in d.execute_script("return window.__in") if m.get("type") == "speak"])

        now = datetime.now(timezone.utc)
        before = speaks_now(a)
        display_set(night="true", night_from=(now - timedelta(hours=1)).strftime("%H:%M"),
                    night_until=(now + timedelta(hours=1)).strftime("%H:%M"))
        time.sleep(32)
        # Quiet hours are the shared ones (#602): the Dark overnight window makes the hub's quiet hours,
        # which a screen follows like any speaker when the app respects them, and only then.
        got = announce(ann, [gid], respect=True)
        case("in quiet hours, respected -> quiet, and no speak reaches the page",
             got == {gid: "quiet"} and speaks_now(a) == before, (got, speaks_now(a) - before))
        got = announce(ann, [gid])
        case("in quiet hours, not respected -> played (Dark overnight alone doesn't silence a screen)",
             got == {gid: "played"} and speaks_now(a) == before + 1, (got, speaks_now(a) - before))
        before = speaks_now(a)
        display_set(night="false", chime_volume="0")
        time.sleep(32)
        got = announce(ann, [gid])
        case("Pop-up sound volume 0 -> unsupported, and no speak reaches the page",
             got == {gid: "unsupported"} and speaks_now(a) == before, (got, speaks_now(a) - before))
        display_set(chime_volume="60")
        time.sleep(32)
        got = announce(ann, [gid])
        case("volume back up -> played", got == {gid: "played"}, got)

        # 9. Nothing logs a clip signature or a speaker ticket. Only counts and redacted lines are printed.
        console = []
        for d in drivers:
            console += [e.get("message", "") for e in d.get_log("browser")]
        with open(LOG) as f:
            server_log = f.read().splitlines()
        tickets = app_a.tickets + app_b.tickets
        sig = [line for line in console + server_log if "sig=" in line]
        tick = [line for line in console + server_log if any(t in line for t in tickets)]
        case(f"no 'sig=' or speaker ticket in {len(server_log)} server and {len(console)} console lines",
             not sig and not tick, f"sig= in {len(sig)}, tickets in {len(tick)}: "
             + " | ".join(redact(x) for x in (sig + tick)[:3]))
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


def main():
    name = make_database()
    os.environ["DB_NAME"] = name
    say(f"database {name} (this run's own)")
    try:
        return run()
    finally:
        try:
            from django.db import connections

            connections.close_all()
        except Exception:  # noqa: BLE001 - Django may not be set up yet
            pass
        if os.environ.get("E2E_KEEP_DB") == "1":
            say(f"kept database {name}")
        else:
            drop_database(name)
            say(f"dropped database {name}")


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "BlackDiamondHub.settings")
    os.environ.setdefault("ALLOWED_HOSTS", f"{IP},localhost")
    os.environ.setdefault("DJANGO_SECRET_KEY", "e2e-only")
    sys.path.insert(0, HERE)
    os.chdir(HERE)
    if sys.argv[1:] == ["serve"]:
        serve()
    else:
        sys.exit(main())
