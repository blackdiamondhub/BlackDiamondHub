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
from broker import catalog, tickets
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
        name = {"board": "Lodge Status"}.get(app_id, "Lodge Board")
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

    def store_entry(self, app_id="dash", perms=(READ, HISTORY, CONTROL), publisher=None):
        """The catalog's entry for ``app_id``; ``publisher`` names who it comes from (None: unknown,
        which the sheet treats as third-party)."""
        entry = version(permissions=list(perms))
        if publisher is not None:
            entry = catalog.Admitted(entry)
            entry.publisher = publisher
        data = catalog_data(entry, app_id=app_id)
        data["apps"][app_id]["name"] = "Lodge Board"
        self.quiet_settings(data)
        p = mock.patch("broker.services._entry", return_value=entry)
        p.start()
        self.addCleanup(p.stop)

    def first_party(self):
        """``consumer()`` kwargs for an app from the hub's verified publisher, on its admitted build."""
        from django.conf import settings

        from .test_control import IMAGE

        return dict(publisher=settings.FIRST_PARTY_PUBLISHERS[0], manifest_image=IMAGE, admitted_image=IMAGE,
                    manifest_fetched_at=timezone.now())

    def marker(self):
        """The third-party marker's geometry on the Control appliances row, or None."""
        return self.browser.execute_script("""
            const m = document.querySelector('.ap-3p'); if (!m) return null;
            const row = m.closest('.ap-perm'), lbl = m.closest('.lbl'), i = m.querySelector('i');
            const span = m.querySelector('span'), box = row.querySelector('.hst-tog');
            const rg = document.createRange(); rg.selectNodeContents(span);
            const lines = [...rg.getClientRects()], cs = getComputedStyle(m);
            const prev = m.previousElementSibling.getBoundingClientRect(), L = lbl.getBoundingClientRect();
            const sw = box ? box.getBoundingClientRect() : null;
            return {title: row.querySelector('b').textContent.trim(), text: m.textContent.trim(),
                    count: document.querySelectorAll('.ap-3p').length, last: !m.nextElementSibling,
                    after: m.previousElementSibling.textContent.trim(),
                    icon: i.className, hidden: i.getAttribute('aria-hidden'), color: cs.color,
                    iconColor: getComputedStyle(i).color, fontSize: cs.fontSize,
                    detailSize: getComputedStyle(m.previousElementSibling).fontSize,
                    gapAbove: m.getBoundingClientRect().top - prev.bottom,
                    iconGap: span.getBoundingClientRect().left - i.getBoundingClientRect().right,
                    lines: new Set(lines.map(r => Math.round(r.top))).size, lefts: lines.map(r => Math.round(r.left)),
                    textLeft: Math.round(span.getBoundingClientRect().left),
                    iconRight: i.getBoundingClientRect().right,
                    iconTop: i.getBoundingClientRect().top, firstLineTop: lines[0].top,
                    firstLineBottom: lines[0].bottom,
                    ellipsis: getComputedStyle(span).textOverflow,
                    switchIn: sw ? sw.right <= innerWidth + 0.5 && sw.left >= L.right - 0.5 : null,
                    switchCentre: sw ? Math.abs((sw.top + sw.bottom) / 2 - (L.top + L.bottom) / 2) : null};""")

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
                self.assertEqual([r["title"] for r in self.rows() if r["title"] != "Show to guests"],
                                 ["See appliances", "See appliance history", "Control appliances"])  # as on Manage
                self.assertEqual(rows["See appliances"]["box"], {"checked": True, "disabled": False})
                self.assertIn("Water heater", rows["See appliances"]["text"])
                self.assertIn("fa-plug", rows["See appliances"]["icon"])
                self.assertIn("fa-chart-line", rows["See appliance history"]["icon"])
                control = rows["Control appliances"]
                self.assertIn("fa-sliders", control["icon"])
                self.assertEqual(control["box"], {"checked": False, "disabled": False})
                self.assertIn("Each appliance also needs Allow control in Settings → Connectors.", control["text"])
                self.assertIn("Water heater: mode", control["text"])
                for r in rows.values():
                    self.assertTrue(r["fits"], r)
                    for raw in ("water_heater", "appliances.", "owner", "off by default"):
                        self.assertNotIn(raw, r["text"], r)

    def assertMarker(self, width):
        m = self.marker()
        self.assertIsNotNone(m, width)
        self.assertEqual((m["title"], m["text"], m["count"], m["last"]),
                         ("Control appliances", "Third-party app, not one of the hub's own.", 1, True))
        self.assertIn("Allow control in Settings → Connectors.", m["after"])
        self.assertIn("fa-circle-info", m["icon"])
        self.assertEqual(m["hidden"], "true")
        self.assertEqual((m["color"], m["iconColor"]), ("rgb(124, 196, 255)", "rgb(124, 196, 255)"))  # --acc2
        self.assertEqual(m["fontSize"], m["detailSize"])
        self.assertAlmostEqual(m["gapAbove"], 4, delta=1)
        self.assertAlmostEqual(m["iconGap"], 6, delta=1)
        self.assertNotEqual(m["ellipsis"], "ellipsis")
        self.assertTrue(m["switchIn"], (width, m))
        self.assertLessEqual(m["switchCentre"], 2, (width, m))
        if width >= 1280:
            self.assertEqual(m["lines"], 1, (width, m))
        else:  # hanging indent: every line starts under the text, the icon on the first line
            self.assertTrue(all(left >= m["textLeft"] - 1 for left in m["lefts"]), m)
            self.assertGreater(m["textLeft"], m["iconRight"])
            self.assertLess(m["iconTop"], m["firstLineBottom"])
        return m

    def open(self, url, width):
        self.phone(width == 390)
        if width != 390:
            self.browser.set_window_size(width, 1000)
        self.browser.get(self.live_server_url + url)
        WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ".ap-perm")))
        self.js("document.querySelectorAll('details').forEach(d => d.open = true);")

    def summary(self):
        return self.js("return [...document.querySelectorAll('details summary')]"
                       ".map(s => s.textContent).find(t => t.includes('Permissions')) || ''")

    def test_a_third_party_app_is_marked_on_install_and_manage(self):
        self.store_entry()  # no verified publisher
        for width in WIDTHS:
            with self.subTest("install", width=width):
                self.open(reverse("hub_settings_store_app", args=["dash"]), width)
                self.assertMarker(width)
                rows = {r["title"]: r for r in self.rows()}
                self.assertEqual(rows["Control appliances"]["box"], {"checked": False, "disabled": False})
                self.assertNotIn("acme", self.js("return document.body.innerText"))
                self.phone(False)
        app = self.consumer(granted=(READ, HISTORY), publisher="acme")
        url = reverse("hub_settings_app_manage", args=["dash"])
        for width in WIDTHS:
            with self.subTest("manage off", width=width):
                self.open(url, width)
                self.assertMarker(width)
                self.assertNotIn("Third-party app", self.summary())  # control isn't granted
                self.assertNotIn("acme", self.js("return document.body.innerText"))
                self.phone(False)
        AppInstall.objects.filter(pk=app.pk).update(granted_permissions=[READ, HISTORY, CONTROL])
        self.open(url, 1920)
        self.assertMarker(1920)
        self.assertIn("See appliances · See appliance history · Control appliances · Third-party app",
                      self.summary())
        self.assertFalse(self.js("return !!document.querySelector('details summary .fa-circle-info')"))

    def test_a_first_party_app_has_no_marker(self):
        from django.conf import settings

        self.store_entry(publisher=settings.FIRST_PARTY_PUBLISHERS[0])
        self.open(reverse("hub_settings_store_app", args=["dash"]), 1920)
        self.assertIsNone(self.marker())
        self.consumer(**self.first_party())
        self.open(reverse("hub_settings_app_manage", args=["dash"]), 1920)
        self.assertIsNone(self.marker())
        self.assertNotIn("Third-party", self.js("return document.body.innerText"))

    def test_manage_shows_control_on_once_granted_and_the_own_row_has_no_switch(self):
        self.quiet_settings()
        self.consumer(perms=(CONTROL, HISTORY, READ), granted=(READ, HISTORY, CONTROL))
        self.browser.set_window_size(1280, 1000)
        self.browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=["dash"]))
        WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ".ap-perm")))
        rows = {r["title"]: r for r in self.rows()}
        self.assertEqual(rows["Control appliances"]["box"], {"checked": True, "disabled": False})
        self.assertEqual([r["title"] for r in self.rows()],
                         ["See appliances", "See appliance history", "Control appliances"])
        self.assertIn("See appliances · See appliance history · Control appliances",
                      self.js("return [...document.querySelectorAll('details summary')]"
                              ".map(s => s.textContent).find(t => t.includes('Permissions')) || ''"))
        self.browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=[self.install.app_id]))
        WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, ".ap-perm")))
        own = [r for r in self.rows() if r["title"] == "Its own appliances"]
        self.assertEqual(len(own), 1, self.rows())
        self.assertIsNone(own[0]["box"])
        self.assertIn("Reads and changes the appliances it connects.", own[0]["text"])
        self.assertNotIn("Turning a permission off may limit features.", self.browser.page_source)  # nothing to save
        # Plain information: shown as is, with no Change to open (UX).
        self.assertTrue(self.browser.find_element(By.ID, "ap-perms-info").is_displayed())
        self.assertEqual(self.js("return [...document.querySelectorAll('summary, .hst-btn')]"
                                 ".filter(e => /^Change$/.test(e.textContent.trim())).length"), 0)

    def test_manage_save_sits_clear_of_its_note(self):
        self.quiet_settings()
        self.consumer(granted=(READ, HISTORY))
        for width in (1920, 390):
            with self.subTest(width=width):
                self.phone(width == 390)
                if width != 390:
                    self.browser.set_window_size(width, 1000)
                self.browser.get(self.live_server_url + reverse("hub_settings_app_manage", args=["dash"]))
                WebDriverWait(self.browser, 15).until(EC.presence_of_element_located((By.CSS_SELECTOR, "[data-save]")))
                gap = self.js("""document.querySelectorAll('details').forEach(d => d.open = true);
                    const b = document.querySelector('[data-save]').getBoundingClientRect();
                    const n = document.querySelector('.ap-save .ap-sub').getBoundingClientRect();
                    return n.top >= b.bottom ? n.top - b.bottom : n.left - b.right;""")
                self.assertGreaterEqual(gap, 14, width)  # Install's 16 px, never touching
                self.phone(False)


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

    def shoot(self, name, url, ready, expect, prep=OPEN, widths=WIDTHS):
        for night in (False, True):
            for width in widths:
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
        from django.conf import settings

        self.store_entry(publisher=settings.FIRST_PARTY_PUBLISHERS[0])  # the marker has its own shots (P7–P9)
        self.shoot("P1-install", reverse("hub_settings_store_app", args=["dash"]), ".ap-perm",
                   ["See appliances", "See appliance history", "Control appliances",
                    "Each appliance also needs Allow control in Settings → Connectors."])

    def test_manage_control_off_and_on(self):
        self.quiet_settings()
        app = self.consumer(granted=(READ, HISTORY), **self.first_party())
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

    def test_third_party_marker(self):
        tick = ("document.querySelectorAll('.ap-perm input[type=checkbox]').forEach(function (b) {"
                " if (b.value.indexOf('appliances.control') === 0) b.checked = true; });")
        want = ["Control appliances", "Third-party app, not one of the hub's own."]
        self.store_entry()
        install = reverse("hub_settings_store_app", args=["dash"])
        self.shoot("P7-third-party-install-off", install, ".ap-3p", want)
        self.shoot("P7-third-party-install-on", install, ".ap-3p", want, prep=self.OPEN + tick)
        app = self.consumer(granted=(READ, HISTORY), publisher="acme")
        manage = reverse("hub_settings_app_manage", args=["dash"])
        self.shoot("P8-third-party-manage-off", manage, ".ap-3p", want)
        AppInstall.objects.filter(pk=app.pk).update(granted_permissions=[READ, HISTORY, CONTROL])
        self.shoot("P8-third-party-manage-on", manage, ".ap-3p", [*want, "Control appliances · Third-party app"])

    def test_third_party_update_review(self):
        """UX r2: the update review card of a third-party app whose update adds Control appliances."""
        data = catalog_data(version("2.0.0", permissions=[READ, HISTORY, CONTROL], changelog="Water heater control"),
                            version("1.2.0", permissions=[READ, HISTORY]), app_id="dash")
        data["apps"]["dash"]["name"] = "Lodge Board"
        self.quiet_settings(data)
        self.consumer(perms=(READ, HISTORY), publisher="acme")
        self.shoot("P10-third-party-update-review", reverse("hub_settings_app_manage", args=["dash"]),
                   "#review .ap-3p", ["Water heater control", "Control appliances",
                                      "Third-party app, not one of the hub's own."], widths=(1920, 390))
        self.assertEqual(self.js("return document.querySelectorAll('#review .ap-3p').length"), 1)

    def test_first_party_has_no_marker(self):
        from django.conf import settings

        self.store_entry(publisher=settings.FIRST_PARTY_PUBLISHERS[0])
        self.shoot("P9-first-party-install", reverse("hub_settings_store_app", args=["dash"]), ".ap-perm",
                   ["Control appliances"], widths=(1920,))
        self.consumer(**self.first_party())
        self.shoot("P9-first-party-manage", reverse("hub_settings_app_manage", args=["dash"]), ".ap-perm",
                   ["Control appliances"], widths=(1920,))
        self.assertNotIn("Third-party", self.js("return document.body.innerText"))

    def test_changes_who(self):
        dash = self.consumer()
        rows = [("mode", "high_demand", "admin", "Stefan"), ("setpoint", 52.0, GUEST, ""),
                ("vacation", True, "admin", "")]
        for i, (control, value, cls, label) in enumerate(rows):
            c = self.submit(control, value, label=label, install_id=dash.pk, app_id="dash", via="page")
            Command.objects.filter(pk=c.pk).update(
                state=OBSERVED, value_observed=value, observed_at=timezone.now(), settled_at=timezone.now(),
                principal_class=cls, app_name="Lodge Board", issued_at=timezone.now() - timedelta(minutes=5 * i + 1))
        # The heater now reads what the newest changes set, so each result box matches its control (UX).
        self.values(mode="high_demand", setpoint=52.0, vacation=True)
        self.shoot("P6-changes-who", reverse("appliances"), ".apc-chg",
                   ["Stefan via Lodge Board", "Guest via Lodge Board", "Someone via Lodge Board"],
)
