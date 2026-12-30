"""End-to-end checks against the stack tests/e2e/run_stack.sh starts.

Run after run_stack.sh: ``pytest -p no:cacheprovider tests/e2e/stack_test.py``.
Tests run in file order and share the stack: the lifecycle test comes last so
nothing else talks to the hub while it waits out the RUNNING_TTL trust window.
"""
import io
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin

import pytest
import requests
from PIL import Image

WORK = Path(__file__).parent / ".work"
ENV = dict(line.split("=", 1) for line in (WORK / "stack.env").read_text().split() if "=" in line)
HUB = ENV["HUB_URL"]
APP = ENV["APP_URL"]
APP_ID = ENV["APP_ID"]
APP_CONTAINER = ENV["APP_CONTAINER"]
HUB_CONTAINER = ENV["HUB_CONTAINER"]
ARTIFACTS = Path(ENV["E2E_ARTIFACTS"])
ARTIFACTS.mkdir(parents=True, exist_ok=True)

TILE_TITLE = "Probe Viewer"
CAM_NAME = "Probe Cam"
# The SDK mounts an app's URLconf at "<id>/".
PAGE = f"/{APP_ID}/"
ICON = f"/apps/{APP_ID}/_raw/static/{APP_ID}/icon.svg"
# broker/lifecycle.py RUNNING_TTL plus margin.
TRUST_WINDOW = 60 + 5
# What e2e_probe's bg view draws.
CAM_SIZE = (64, 36)
CAM_RGB = (30, 90, 160)
# Hub requests that refresh (or bypass) the trust window for the app.
APP_TRAFFIC = re.compile(rf"/_broker/|/apps/{APP_ID}[/?]|supervisor/apps/{APP_ID}/")
# The egress gateway's own reports use the broker's gateway.* ops with the
# gateway's credential, never an app token. The hub never counts them as an
# app's activity (egress/tests/test_channel.py NotAppActivityTests; a hub
# without the endpoint refuses them before any app is looked up), and they
# arrive on their own schedule, so they aren't app traffic here. Every other
# broker call still is.
GATEWAY_OP = re.compile(r"/_broker/rpc/gateway\.[A-Za-z0-9_]+")
# The supervisor's hub-level probe: bdh-supervisor's fence_hub_level asks
# GET /_broker/level, with no credential, on every reconcile pass (~15 s) while
# an app with min_hub > 0 runs (e2e_probe has min_hub 1 so this is exercised).
# The hub answers it in BrokerPortMiddleware before any app is looked up, so it
# never refreshes an app's trust window or idle clock
# (broker/tests/test_level_probe.py LevelProbeNotAppActivityTests). Exact path
# and GET/HEAD only.
LEVEL_PROBE = "/_broker/level"
# The logged request path: an access-log request line ("POST /p?q HTTP/1.1") or
# Django's "Forbidden: /p" style warning. Only the path, never the query string.
LOGGED_PATH = re.compile(r'"[A-Z]+ ([^\s"?]+)|\b(?:Forbidden|Not Found|Bad Request|Unauthorized): ([^\s?]+)')
# An access-log request line's method and whole target (query string included).
LEVEL_REQUEST = re.compile(r'"(GET|HEAD) ([^\s"]+)(?: HTTP/[0-9.]+)?"')


def app_traffic(log):
    """The hub log lines that refresh (or bypass) the app's trust window."""
    return [line for line in log.splitlines()
            if APP_TRAFFIC.search(line) and not _gateway_op(line) and not _level_probe(line)]


def _gateway_op(line):
    """True only when the line's logged request path is exactly a gateway.* op.
    A line whose path can't be read still counts as app traffic."""
    m = LOGGED_PATH.search(line)
    path = m and (m.group(1) or m.group(2))
    return bool(path and GATEWAY_OP.fullmatch(path))


def _level_probe(line):
    """True only for an access-log line of a GET or HEAD whose path is exactly the level route."""
    m = LEVEL_REQUEST.search(line)
    return bool(m and m.group(2) == LEVEL_PROBE)


def test_app_traffic_ignores_only_the_gateway_reports():
    # Real lines from a run where a gateway report landed in the quiet spell (a hub without the endpoint).
    gateway = ("2026-12-06 10:19:13,448 WARNING  Forbidden: /_broker/rpc/gateway.egress_report\n"
               '10.213.255.254:36230 - - [06/Dec/2026:10:19:13] "POST /_broker/rpc/gateway.egress_report" 403 89\n'
               '10.213.255.254:36231 - - [06/Dec/2026:10:19:14] "POST /_broker/rpc/gateway.egress_report" 200 31\n')
    assert app_traffic(gateway) == []
    # Negative controls: the app's own broker calls and page loads still count, from any address,
    # and so does anything only resembling a gateway op.
    app = ('10.213.7.2:40112 - - [06/Dec/2026:10:19:15] "POST /_broker/rpc/events.subscribe" 200 12\n'
           '10.213.255.254:36232 - - [06/Dec/2026:10:19:15] "POST /_broker/rpc/state.keys" 403 70\n'
           f'127.0.0.1:5000 - - [06/Dec/2026:10:19:16] "GET /apps/{APP_ID}/ HTTP/1.1" 200 900\n'
           "2026-12-06 10:19:17,001 WARNING  Forbidden: /_broker/rpc/gateway_egress_report\n"
           '10.213.7.2:40113 - - [06/Dec/2026:10:19:18] "POST /_broker/rpc/gateway.egress_report.x/y" 404 9\n'
           # The gateway op named only in an app request's query string is still app traffic.
           '10.213.7.2:40114 - - [06/Dec/2026:10:19:19] "POST /_broker/rpc/state.keys?x=/_broker/rpc/gateway.egress_report" 200 12\n'
           f'127.0.0.1:5000 - - [06/Dec/2026:10:19:20] "GET /apps/{APP_ID}/?next=/_broker/rpc/gateway.egress_report HTTP/1.1" 200 900\n'
           '2026-12-06 10:19:21,001 WARNING  Forbidden: /_broker/rpc/state.keys?u=/_broker/rpc/gateway.egress_report\n')
    assert len(app_traffic(app)) == 8
    assert len(app_traffic(gateway + app)) == 8


def test_app_traffic_ignores_only_the_level_probe():
    # Real lines from bdh-app-door-watch's stack-e2e (a min_hub 1 app running in the quiet spell).
    probes = ('10.0.131.128:40800 - - [30/Dec/2026:17:29:51] "GET /_broker/level" 200 35\n'
              '10.0.131.128:36096 - - [30/Dec/2026:17:30:07] "HEAD /_broker/level HTTP/1.1" 200 0\n')
    assert app_traffic(probes) == []
    # Negative controls: other methods, near-miss paths, query strings and the path named elsewhere.
    others = ('10.0.131.128:40801 - - [30/Dec/2026:17:29:52] "POST /_broker/level" 405 20\n'
              '10.0.131.128:40802 - - [30/Dec/2026:17:29:53] "GET /_broker/level/" 404 9\n'
              '10.0.131.128:40803 - - [30/Dec/2026:17:29:54] "GET /_broker/levelx" 404 9\n'
              '10.0.131.128:40804 - - [30/Dec/2026:17:29:55] "GET /_broker/level?app=e2e_probe" 200 35\n'
              '10.213.7.2:40805 - - [30/Dec/2026:17:29:56] "POST /_broker/rpc/state.keys?x=/_broker/level" 200 12\n'
              f'127.0.0.1:5000 - - [30/Dec/2026:17:29:57] "GET /apps/{APP_ID}/?next=/_broker/level HTTP/1.1" 200 9\n'
              "2026-12-30 17:29:58,001 WARNING  Not Found: /_broker/level\n")
    assert len(app_traffic(others)) == 7
    assert len(app_traffic(probes + others)) == 7

# The suite browses as a signed-in admin (run_stack.sh makes the session):
# guests only get the apps an admin shared with them (#469), and the fixture
# apps aren't shared. test_guest_gate covers what guests get.
SESSION = ENV.get("HUB_SESSION", "")
HTTP = requests.Session()
if SESSION:
    HTTP.headers["Cookie"] = f"sessionid={SESSION}"


def sign_in(driver):
    """Give ``driver`` the admin session; cookies ignore the port, so app ports get it too."""
    if SESSION:
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setCookie", {"name": "sessionid", "value": SESSION, "url": HUB})


def poll(what, check, timeout, interval=1.0):
    """``check()``'s first truthy result, or fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    last = None
    while True:
        try:
            result = check()
            if result:
                return result
            last = result
        except (requests.RequestException, subprocess.CalledProcessError, ValueError) as exc:
            last = exc
        if time.monotonic() >= deadline:
            pytest.fail(f"timed out after {timeout}s waiting for {what} (last: {last!r})")
        time.sleep(interval)


def get(url, **kwargs):
    kwargs.setdefault("timeout", 60)
    return HTTP.get(urljoin(HUB, url), **kwargs)


def container():
    """The app container's identity and state, or None when it doesn't exist."""
    proc = subprocess.run(["docker", "inspect", APP_CONTAINER], capture_output=True, text=True)
    if proc.returncode:
        if "No such object" in proc.stderr:
            return None
        proc.check_returncode()
    state = json.loads(proc.stdout)[0]
    return {"id": state["Id"], "started": state["State"]["StartedAt"],
            "restarts": state["RestartCount"], "running": state["State"]["Running"]}


def manage(code):
    subprocess.run(["docker", "exec", HUB_CONTAINER, "/app/.venv/bin/python", "manage.py", "shell", "-c", code],
                   check=True, capture_output=True, text=True, timeout=120)


def hub_log(since=None):
    cmd = ["docker", "logs", *(["--since", f"{since:.3f}"] if since else []), HUB_CONTAINER]
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout


def assert_image(url, resp=None):
    """``url`` serves a well-formed image of the type it claims; returns it decoded (None for SVG)."""
    resp = resp or get(url)
    assert resp.status_code == 200, f"{url}: {resp.status_code}"
    kind = resp.headers.get("Content-Type", "").split(";")[0].strip()
    assert kind.startswith("image/"), f"{url}: Content-Type {kind!r}"
    if kind == "image/svg+xml":
        try:
            root = ET.fromstring(resp.content)
        except ET.ParseError as exc:
            pytest.fail(f"{url}: not SVG ({exc}): {resp.content[:80]!r}")
        assert root.tag == "{http://www.w3.org/2000/svg}svg", f"{url}: root element {root.tag!r}"
        return None
    try:
        Image.open(io.BytesIO(resp.content)).verify()
        img = Image.open(io.BytesIO(resp.content))
        img.load()
    except Exception as exc:
        pytest.fail(f"{url}: {kind} body isn't a decodable image ({exc}): {resp.content[:80]!r}")
    assert Image.MIME.get(img.format) == kind, f"{url}: {kind} but the body is {img.format}"
    assert img.width > 0 and img.height > 0, f"{url}: {img.size}"
    return img


def assert_probe_cam(url, resp=None):
    img = assert_image(url, resp)
    assert img is not None and img.size == CAM_SIZE, f"{url}: not the probe's cam image"
    assert img.convert("RGB").getpixel((0, 0)) == CAM_RGB, f"{url}: not the probe's cam image"


def open_app():
    """GET the app's page through the hub's proxy port, riding out the "Starting…" page."""
    def ok():
        resp = HTTP.get(APP + PAGE, timeout=60)
        if resp.status_code == 503:
            return None
        assert resp.status_code == 200, resp.status_code
        return resp
    resp = poll("the app page", ok, timeout=120)
    assert 'id="probe-header"' in resp.text
    return resp


def settled(quiet=10, timeout=90):
    """The app container once it has kept the same identity, running, for ``quiet`` s."""
    give_up = time.monotonic() + timeout
    seen, since = None, time.monotonic()
    while True:
        now = container()
        if now != seen or not (now and now["running"]):
            seen, since = now, time.monotonic()
        elif time.monotonic() - since >= quiet:
            return seen
        if time.monotonic() >= give_up:
            pytest.fail(f"app container didn't settle within {timeout}s (last: {seen})")
        time.sleep(1)


@pytest.fixture(scope="module")
def saver():
    """The screensaver API once it shows the fixture's cam (the site picks it; providers are gathered async)."""
    def with_cam():
        body = get("/display/api/saver/").json()
        return body if body.get("layers") else None
    return poll("the saver to list the probe cam", with_cam, timeout=90, interval=2)


def probe_cam(saver):
    """The probe's one live picture, as the saver API hands it out."""
    layer, = saver["layers"]
    assert (layer["id"], layer["kind"]) == (f"{APP_ID}.cam", "live"), layer
    item, = layer["items"]
    return item


# --- (c) the hub shows the app --------------------------------------------------

def test_home_tile_uses_display_name():
    page = poll("the probe tile on the home page",
                lambda: (r := get("/")).ok and TILE_TITLE in r.text and r, timeout=90, interval=2)
    (ARTIFACTS / "home.html").write_text(page.text)
    assert ICON in page.text
    assert f'href="/apps/{APP_ID}{PAGE}"' in page.text
    assert not re.search(rf">\s*{APP_ID}\s*<", page.text), "tile labelled with the app id"


def test_shell_page_shows_the_app():
    shell = get(f"/apps/{APP_ID}{PAGE}")
    assert shell.status_code == 200
    assert TILE_TITLE in shell.text
    try:
        from selenium import webdriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait
    except ImportError:
        pytest.skip("selenium not installed")
    opts = webdriver.ChromeOptions()
    for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1280,800"):
        opts.add_argument(arg)
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(60)
    # base.html loads Bootstrap from a CDN with a blocking <script> in <head>; a
    # stalled CDN fetch once kept the parser from ever reaching the iframe. The
    # test is about the hub and the app, so keep third-party hosts out of it.
    driver.execute_cdp_cmd("Network.enable", {})
    driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["*cdn.jsdelivr.net*", "*cdnjs.cloudflare.com*"]})
    sign_in(driver)
    try:
        driver.get(urljoin(HUB, f"/apps/{APP_ID}{PAGE}"))
        frame = WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.TAG_NAME, "iframe")))
        driver.switch_to.frame(frame)
        # The iframe shows "Starting…" (reloading itself) until the app answers.
        header = WebDriverWait(driver, 120).until(EC.visibility_of_element_located((By.ID, "probe-header")))
        assert header.text == TILE_TITLE
        driver.switch_to.default_content()
        driver.save_screenshot(str(ARTIFACTS / "shell.png"))
    except Exception:
        driver.save_screenshot(str(ARTIFACTS / "shell-failed.png"))
        raise
    finally:
        driver.quit()


def as_guest(url, **kwargs):
    """A request with no session: a guest."""
    kwargs.setdefault("timeout", 60)
    return requests.get(urljoin(HUB, url), **kwargs)


def share(on):
    manage(f"from hub import guest_access; guest_access.share({APP_ID!r}, {bool(on)!r}, by='e2e')")


def _ws_session(path, timeout):
    """Open ``path`` on the app port as a guest browser would (Origin, no
    cookie). ``{"refused": status}`` if the handshake is refused, else
    ``{"first": text}``; with ``timeout``, the probe is then hidden from guests
    and ``"code"``/``"closed_after"`` say how the hub closed the open socket."""
    import asyncio

    import aiohttp

    async def run():
        url = APP.replace("http", "ws", 1) + path
        async with aiohttp.ClientSession() as session:
            try:
                ws = await session.ws_connect(url, origin=APP, timeout=10)
            except aiohttp.WSServerHandshakeError as exc:
                return {"refused": exc.status}
            if path.endswith("/echo"):
                await ws.send_str("hi")
            first = await ws.receive(timeout=10)
            out = {"first": first.data if first.type == aiohttp.WSMsgType.TEXT else None}
            if timeout:
                if out["first"] is not None:
                    # Unshare while the socket is open; the hub must close it.
                    await asyncio.to_thread(share, False)
                    started = time.monotonic()
                    while True:
                        msg = await ws.receive(timeout=timeout)
                        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                            break
                    out["closed_after"] = time.monotonic() - started
                    out["code"] = ws.close_code
            await ws.close()
            return out

    return asyncio.run(run())


def test_guest_gate():
    """Without a session (a guest), the unshared probe is gone everywhere."""
    shell = f"/apps/{APP_ID}{PAGE}"
    assert as_guest(shell).status_code == 404
    assert as_guest(APP + PAGE).status_code == 404
    assert as_guest(APP + "/_bdh/push/info").status_code == 404
    assert TILE_TITLE not in as_guest("/").text
    assert as_guest(f"/apps/{APP_ID}/_raw/{APP_ID}/bg.png").status_code == 404
    saver = as_guest("/display/api/saver/").json()
    assert not [layer for layer in saver.get("layers") or () if layer["id"].startswith(APP_ID + ".")]
    # A hidden app's sockets are refused before accept, like a missing app's.
    assert _ws_session(f"/{APP_ID}/echo", timeout=0) == {"refused": 403}
    assert _ws_session("/_bdh/push", timeout=0) == {"refused": 403}


class TestSharedWithGuests:
    """The probe shared with guests: everything an anonymous visitor (a guest
    screen) uses works for real, through the real stack (R-7): the iframe, the
    saver's media, the app's websocket and push. The last test hides it again
    with a guest socket open."""

    @pytest.fixture(scope="class", autouse=True)
    def shared(self):
        share(True)
        poll("guests to get the shared probe",
             lambda: as_guest(f"/apps/{APP_ID}{PAGE}").status_code == 200, 30, interval=2)
        yield
        share(False)
        poll("guests to lose the probe again",
             lambda: as_guest(f"/apps/{APP_ID}{PAGE}").status_code == 404, 30, interval=2)

    def test_tile_and_app_port(self):
        poll("the probe tile for guests", lambda: TILE_TITLE in as_guest("/").text, 30, interval=2)

        def page():
            resp = as_guest(APP + PAGE)
            if resp.status_code == 503:   # "Starting…" while it wakes; must end in 200
                return None
            assert resp.status_code == 200, resp.status_code
            return resp
        resp = poll("the probe page for a guest", page, timeout=120)
        assert 'id="probe-header"' in resp.text
        assert resp.headers["Cache-Control"].startswith("private, no-cache")

    def test_iframe_renders_for_a_guest(self):
        try:
            from selenium import webdriver
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.webdriver.support.ui import WebDriverWait
        except ImportError:
            pytest.skip("selenium not installed")
        opts = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1280,800"):
            opts.add_argument(arg)
        driver = webdriver.Chrome(options=opts)
        driver.set_page_load_timeout(60)
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["*cdn.jsdelivr.net*", "*cdnjs.cloudflare.com*"]})
        try:
            driver.get(urljoin(HUB, f"/apps/{APP_ID}{PAGE}"))
            frame = WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.TAG_NAME, "iframe")))
            driver.switch_to.frame(frame)
            header = WebDriverWait(driver, 120).until(EC.visibility_of_element_located((By.ID, "probe-header")))
            assert header.text == TILE_TITLE
            driver.switch_to.default_content()
            driver.save_screenshot(str(ARTIFACTS / "shell-guest.png"))
        except Exception:
            driver.save_screenshot(str(ARTIFACTS / "shell-guest-failed.png"))
            raise
        finally:
            driver.quit()

    def test_saver_media_for_a_guest(self):
        def with_cam():
            body = as_guest("/display/api/saver/").json()
            return body if body.get("layers") else None
        cam = probe_cam(poll("the guest saver to list the probe cam", with_cam, timeout=90, interval=2))
        resp = as_guest(cam["url"])
        assert_probe_cam(cam["url"], resp)
        assert resp.headers["Cache-Control"].startswith("private, no-cache")

    def test_websocket_and_push_for_a_guest(self):
        assert as_guest(APP + "/_bdh/push/info").status_code == 200
        echo = poll("the probe's websocket for a guest",
                    lambda: (r := _ws_session(f"/{APP_ID}/echo", timeout=0)).get("first") and r, 120, interval=3)
        assert echo["first"] == "guest:hi"
        push = _ws_session("/_bdh/push", timeout=0)
        hello = json.loads(push["first"])
        assert hello["t"] == "hello" and hello["patterns"] == [f"{APP_ID}/#"], hello

    def test_hiding_closes_an_open_guest_socket(self):
        # guest_access.RECHECK_EVERY (15 s) plus margin; 4403 after accept.
        got = _ws_session(f"/{APP_ID}/echo", timeout=40)
        assert got["first"] == "guest:hi"
        assert got["code"] == 4403, got
        assert got["closed_after"] < 25, got
        assert as_guest(f"/apps/{APP_ID}{PAGE}").status_code == 404


# --- (a) every image URL the hub hands out is an image --------------------------

def test_saver_and_tile_images(saver):
    cam = probe_cam(saver)
    assert cam["label"] == CAM_NAME
    assert cam["url"].startswith(f"/apps/{APP_ID}/_raw/"), cam
    urls = [cam["url"], ICON, *saver["stock"], *(p["url"] for p in saver["photos"])]
    assert_probe_cam(urls[0])
    for url in urls[1:]:
        assert_image(url)


def is_asleep():
    c = container()
    return c is None or not c["running"]


@pytest.fixture
def asleep():
    """Stop the app through the supervisor right before each test that needs it asleep."""
    manage(f"from broker import supervisor; supervisor.stop({APP_ID!r})")
    poll("the app to stop", is_asleep, timeout=60)


def test_sleeping_app_cam_image(saver, asleep):
    assert is_asleep()
    url = probe_cam(saver)["url"]
    resp = get(url)
    assert resp.status_code != 404, f"{url}: 404 while the app sleeps"
    assert_probe_cam(url, resp)


def test_sleeping_app_tile_icon(asleep):
    assert is_asleep()
    # Served from the hub's per-version copy, or by waking the app.
    assert_image(ICON)


# --- (b) opening an app inside its trust window doesn't recreate it -------------

def test_reopen_after_trust_window_keeps_container():
    # The fixture needs a hub level, so the supervisor's level probes land in the quiet spell.
    catalog = json.loads((Path(ENV["WORK_DIR"]) / "catalog" / "catalog.json").read_text())
    assert all(v.get("min_hub", 0) >= 1 for v in catalog["apps"][APP_ID]["versions"])
    open_app()
    # settled() outlasts the app's one boot-time broker call (events.subscribe), the
    # last thing that refreshes the hub's trust window before the quiet spell.
    before = settled()
    quiet_from = time.time()
    # Watch through docker only: any request to the hub about the app would wake it
    # or refresh the trust window and hide the bug.
    while time.time() - quiet_from < TRUST_WINDOW:
        assert container() == before, "app container changed while idle"
        time.sleep(5)
    traffic = app_traffic(hub_log(since=quiet_from))
    assert not traffic, "app traffic during the quiet spell refreshed the trust window:\n" + "\n".join(traffic)
    open_app()
    after = settled()
    assert after["id"] == before["id"], (
        f"reopening recreated the app container ({before['id'][:12]} -> {after['id'][:12]})")
    assert after["started"] == before["started"], "reopening restarted the app container"
    assert after["restarts"] == before["restarts"]


# --- the hub served no errors ----------------------------------------------------

ERROR_STATUS = re.compile(r'"[A-Z]+ [^"]*" (5\d\d) ')


def test_no_server_errors_in_hub_log():
    log = hub_log()
    # 503 is the proxy's designed "Starting…" page (Retry-After) for a waking app.
    errors = [line for line in log.splitlines()
              if (m := ERROR_STATUS.search(line)) and m.group(1) != "503"]
    errors += [line for line in log.splitlines() if "Internal Server Error" in line or "Traceback" in line]
    assert not errors, "\n".join(errors[:50])
