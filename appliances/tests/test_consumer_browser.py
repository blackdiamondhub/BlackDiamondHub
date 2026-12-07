"""M3 PR2 in a real browser.

- ``TicketBridgeTests`` (CI): the hub shell frames a stand-in app on its own port, exactly as in
  production. The app asks ``bdh.ticket``; the shell mints a page ticket for the frame's app and the
  signed-in session, and answers that frame only. A frame on another origin gets nothing, and the
  ``app_id`` comes from the frame, never the message.
- ``PermRowsFlowTests`` (CI): the appliance permission rows on the install sheet and Manage (UX).
- ``ConsumerShotsTests``: the UX screenshots; only with ``BDH_SHOTS=<dir>``.
"""
import base64
import os
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock, skipUnless

from django.test import override_settings, tag
from django.urls import reverse
from django.utils import timezone
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from appliances.control.common import GUEST, OBSERVED
from appliances.models import Command
from broker import tickets
from broker.models import AppInstall
from broker.tests.base import make_install, manifest, reset_broker, supervisor_runs_installs
from broker.tests.test_supervisor import catalog_data, version
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from .test_control_browser import FAKE, ControlsRig

SHOTS = os.environ.get("BDH_SHOTS", "")
READ = "appliances.read:water_heater/1"
HISTORY = "appliances.history:water_heater/1"
CONTROL = "appliances.control:water_heater/1"
ALL = "appliances.read:*"
WIDTHS = (1920, 1280, 390)

APP_PAGE = """<!doctype html><title>Dash</title><p>Dash</p>
<iframe id=child src="{child}" width=40 height=40></iframe>
<script>
window.replies = [];
window.addEventListener('message', function (e) {{
  if (e.data && e.data.type === 'bdh.ticket.result') window.replies.push({{origin: e.origin, data: e.data}});
}});
window.ask = function (rid, extra) {{
  var m = {{bdh: 1, type: 'bdh.ticket', key: 'heater', control: 'mode', value: 'eco', request_id: rid}};
  for (var k in (extra || {{}})) m[k] = extra[k];
  parent.postMessage(m, '*');
}};
</script>"""
# Another origin, inside the app's frame: asks the shell straight (top) and through its parent.
CHILD_PAGE = """<!doctype html><title>Other</title><script>
window.replies = [];
window.addEventListener('message', function (e) { window.replies.push(e.data); });
var m = {bdh: 1, type: 'bdh.ticket', key: 'heater', control: 'mode', value: 'eco', request_id: 'evil'};
top.postMessage(m, '*');
parent.postMessage(m, '*');
</script>"""


def serve(body):
    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            data = body().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class ConsumerRig(ControlsRig):
    def consumer(self, app_id="dash", perms=(READ, HISTORY, CONTROL), granted=None, **kw):
        name = {"board": "Lodge Board"}.get(app_id, "Dashboard")
        m = manifest(id=app_id, name=name, permissions=list(perms), tiles=[{
            "title": name, "url": f"/{app_id}/", "url_name": f"{app_id}:index", "icon": "", "section": "lodge",
            "subtitle": "", "order": 5, "modes": ["admin"]}])
        kw.setdefault("runtime", AppInstall.CONTAINER)
        kw.setdefault("version", "1.2.0")
        return make_install(app_id, manifest=m, requested=list(perms),
                            grants=list(perms) if granted is None else list(granted), **kw)

    def quiet_settings(self, data=None):
        data = data or {"schema": 1, "apps": {}}
        for name, kw in (("broker.catalog.snapshot", {"return_value": data}),
                         ("hub_settings.apps_views._catalog", {"return_value": data}),
                         ("hub_settings.apps_views._live_all", {"return_value": {}}),
                         ("hub_settings.apps_views._missing_ha", {"return_value": []}),
                         ("hub_settings.resources.memory", {"return_value": {
                             "total_mb": 4096, "used_mb": 1024, "available_mb": 3072}}),
                         ("hub_settings.resources.disk", {"return_value": {
                             "total_mb": 61440, "used_mb": 35840, "available_mb": 23552}})):
            p = mock.patch(name, **kw)
            p.start()
            self.addCleanup(p.stop)

    def store_entry(self, app_id="dash", perms=(READ, HISTORY, CONTROL)):
        entry = version(permissions=list(perms))
        data = catalog_data(entry, app_id=app_id)
        data["apps"][app_id]["name"] = "Dashboard"
        self.quiet_settings(data)
        p = mock.patch("broker.services._entry", return_value=entry)
        p.start()
        self.addCleanup(p.stop)

    def rows(self):
        return self.browser.execute_script("""
            return [...document.querySelectorAll('.ap-perm')].map(r => {
                const box = r.querySelector('input[type=checkbox]');
                return {title: r.querySelector('b').textContent.trim(), text: r.querySelector('.lbl').textContent,
                        icon: (r.querySelector('i.fa-solid') || {}).className || '',
                        box: box ? {checked: box.checked, disabled: box.disabled} : null,
                        fits: r.getBoundingClientRect().right <= innerWidth + 0.5};
            });""")


@tag("selenium")
@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class TicketBridgeTests(ConsumerRig, SeleniumTestCase):
    FRAME = (By.ID, "bdh-app-frame")

    def setUp(self):
        super().setUp()
        self.rig()
        self.child = serve(lambda: CHILD_PAGE)
        self.addCleanup(self.child.server_close)
        self.addCleanup(self.child.shutdown)
        child_url = f"http://127.0.0.1:{self.child.server_address[1]}/"
        self.app = serve(lambda: APP_PAGE.format(child=child_url))
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        port = self.app.server_address[1]
        self.dash = self.consumer(port=port, upstream=f"http://127.0.0.1:{port}", runtime=AppInstall.CONTAINER,
                                  version="1.2.0", manifest_fetched_at=timezone.now())
        reset_broker()
        self.addCleanup(reset_broker)
        supervisor_runs_installs(self)
        self.minted = []
        real = tickets.mint_page
        p = mock.patch.object(tickets, "mint_page", side_effect=lambda **kw: self.minted.append(kw) or real(**kw))
        p.start()
        self.addCleanup(p.stop)
        login_via_browser(self.browser, self.live_server_url)

    def open_app(self):
        self.browser.get(f"{self.live_server_url}/apps/dash/")
        wait_for_paint(self.browser)
        frame = WebDriverWait(self.browser, 15).until(EC.presence_of_element_located(self.FRAME))
        self.browser.switch_to.frame(frame)
        WebDriverWait(self.browser, 15).until(lambda d: d.execute_script("return !!window.ask"))

    def replies(self, n):
        WebDriverWait(self.browser, 15).until(lambda d: len(d.execute_script("return window.replies")) >= n)
        return self.browser.execute_script("return window.replies")

    def test_a_framed_page_gets_a_ticket_for_its_own_app(self):
        self.open_app()
        self.browser.execute_script("window.ask('r1', {app_id: 'someone_else'})")
        (reply,) = self.replies(1)
        self.assertEqual(reply["origin"], self.live_server_url)
        data = reply["data"]
        self.assertEqual((data["ok"], data["request_id"], data["expires_in"]), (True, "r1", tickets.TTL), data)
        self.dash.refresh_from_db()
        claim = tickets.verify(data["ticket"], app_id="dash", install_pk=self.dash.pk,
                               generation=self.dash.generation, key="heater", control="mode", value="eco",
                               request_id="r1")
        self.assertEqual((claim.uid, claim.cls), (self.admin.pk, "admin"))
        self.assertEqual([m["app_id"] for m in self.minted], ["dash"])  # from the frame, not the message

    def test_a_refusal_comes_back_in_the_seams_words(self):
        self.open_app()
        self.browser.execute_script("window.ask('r2', {value: 'turbo'})")
        (reply,) = self.replies(1)
        self.assertEqual(reply["data"], {"ok": False, "error": "invalid_value", "type": "bdh.ticket.result",
                                         "request_id": "r2"})
        self.assertEqual(self.minted, [])

    def test_another_origin_gets_nothing(self):
        self.open_app()
        self.browser.execute_script("window.ask('r3')")
        self.replies(1)  # the app's own ask is answered, so the shell was listening throughout
        self.browser.switch_to.frame(self.browser.find_element(By.ID, "child"))
        time.sleep(1.5)
        self.assertEqual(self.browser.execute_script("return window.replies"), [])
        self.assertEqual([m["request_id"] for m in self.minted], ["r3"])


@tag("selenium")
class PermRowsFlowTests(ConsumerRig, SeleniumTestCase):
    def setUp(self):
        super().setUp()
        self.rig()
        login_via_browser(self.browser, self.live_server_url)

    def test_the_install_sheet(self):
        self.store_entry()
        for width in (1920, 390):
            with self.subTest(width=width):
                self.browser.set_window_size(width, 1000)
                self.browser.get(self.live_server_url + reverse("hub_settings_store_app", args=["dash"]))
                WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ".ap-perm")))
                rows = {r["title"]: r for r in self.rows()}
                self.assertEqual(rows["See appliances"]["box"], {"checked": True, "disabled": False})
                self.assertIn("Water heater", rows["See appliances"]["text"])
                self.assertIn("fa-plug", rows["See appliances"]["icon"])
                self.assertIn("fa-chart-line", rows["See appliance history"]["icon"])
                control = rows["Control appliances"]
                self.assertIn("fa-sliders", control["icon"])
                self.assertEqual(control["box"], {"checked": False, "disabled": False})
                self.assertIn("Each appliance also needs Allow control in Settings → Connectors.", control["text"])
                self.assertIn("Water heater: mode", control["text"])
                for r in rows.values():
                    self.assertTrue(r["fits"], r)
                    for raw in ("water_heater", "appliances.", "owner", "off by default"):
                        self.assertNotIn(raw, r["text"], r)

    def test_manage_shows_control_on_once_granted_and_the_own_row_has_no_switch(self):
        self.quiet_settings()
        self.consumer(granted=(READ, HISTORY, CONTROL))
        self.browser.set_window_size(1280, 1000)
        self.browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=["dash"]))
        WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ".ap-perm")))
        rows = {r["title"]: r for r in self.rows()}
        self.assertEqual(rows["Control appliances"]["box"], {"checked": True, "disabled": False})
        self.browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=[self.install.app_id]))
        WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ".ap-perm")))
        own = [r for r in self.rows() if r["title"] == "Its own appliances"]
        self.assertEqual(len(own), 1, self.rows())
        self.assertIsNone(own[0]["box"])
        self.assertIn("Reads and changes the appliances it connects.", own[0]["text"])
        self.assertNotIn("Turning a permission off may limit features.", self.browser.page_source)  # nothing to save


@tag("selenium")
@skipUnless(SHOTS, "the screenshot sweep runs only with BDH_SHOTS=<dir>")
@override_settings(BDH_DEVICE_WRITE_HOSTS=FAKE)
class ConsumerShotsTests(ConsumerRig, SeleniumTestCase):
    def setUp(self):
        super().setUp()
        self.rig()
        login_via_browser(self.browser, self.live_server_url)
        AppInstall.objects.filter(pk=self.install.pk).update(version="1.0.0")
        self.out = Path(SHOTS)
        self.out.mkdir(parents=True, exist_ok=True)

    OPEN = "document.querySelectorAll('details').forEach(function (d) { d.open = true; });"

    def shoot(self, name, url, ready, expect, prep=OPEN):
        for night in (False, True):
            for width in WIDTHS:
                phone = width == 390
                if phone:
                    self.phone(True)
                else:
                    self.phone(False)
                    self.browser.set_window_size(width, 1080)
                self.browser.get(self.live_server_url + url)
                WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ready)))
                self.js("document.body.classList.toggle('theme-night', arguments[0]);" + prep, night)
                for want in expect:
                    self.assertIn(want, self.js("return document.body.innerText"), (name, width, night))
                time.sleep(0.25)
                h = self.js("return Math.ceil(Math.max(innerHeight, ...Array.from(document.querySelectorAll("
                            "'body *')).filter(function (e) { return e.getClientRects().length; })"
                            ".map(function (e) { return e.getBoundingClientRect().bottom + scrollY; })) + 24)")
                self.browser.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": h, "deviceScaleFactor": 2 if phone else 1, "mobile": phone})
                png = self.browser.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})["data"]
                (self.out / f"{name}-{'phone' if phone else width}-{'night' if night else 'day'}.png").write_bytes(
                    base64.b64decode(png))
                self.phone(False)

    def test_install_sheet(self):
        self.store_entry()
        self.shoot("P1-install", reverse("hub_settings_store_app", args=["dash"]), ".ap-perm",
                   ["See appliances", "See appliance history", "Control appliances",
                    "Each appliance also needs Allow control in Settings → Connectors."])

    def test_manage_control_off_and_on(self):
        self.quiet_settings()
        app = self.consumer(granted=(READ, HISTORY))
        url = reverse("hub_settings_app_manage", args=["dash"])
        self.shoot("P2-manage-control-off", url, ".ap-perm", ["Control appliances"])
        AppInstall.objects.filter(pk=app.pk).update(granted_permissions=[READ, HISTORY, CONTROL])
        self.shoot("P3-manage-control-on", url, ".ap-perm", ["Control appliances"])

    def test_all_appliances(self):
        self.quiet_settings()
        self.consumer("board", perms=(ALL,))
        self.shoot("P4-all-appliances", reverse("hub_settings_app_manage", args=["board"]), ".ap-perm",
                   ["See appliances", "All appliances"])

    def test_own_binding(self):
        self.quiet_settings()
        self.shoot("P5-own-binding", reverse("hub_settings_app_manage", args=[self.install.app_id]), ".ap-perm",
                   ["Its own appliances", "Reads and changes the appliances it connects."])

    def test_changes_who(self):
        dash = self.consumer()
        rows = [("mode", "high_demand", "admin", "Stefan"), ("setpoint", 52.0, GUEST, ""),
                ("vacation", True, "admin", "")]
        for i, (control, value, cls, label) in enumerate(rows):
            c = self.submit(control, value, label=label, install_id=dash.pk, app_id="dash", via="page")
            Command.objects.filter(pk=c.pk).update(
                state=OBSERVED, value_observed=value, observed_at=timezone.now(), settled_at=timezone.now(),
                principal_class=cls, app_name="Dashboard", issued_at=timezone.now() - timedelta(minutes=5 * i + 1))
        self.shoot("P6-changes-who", reverse("appliances"), ".apc-chg",
                   ["Stefan via Dashboard", "Guest via Dashboard", "Someone via Dashboard"],
)
