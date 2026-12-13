"""The hub tells the app in its frame when the screensaver comes up and goes away.

The hub's own ``/apps/notes/`` shell frames a stand-in app on its own port, as
in production, and the app page records every message it gets. The browser
only delivers a postMessage whose target origin matches the frame, so a
recorded message proves the hub addressed the app's origin; the exact target
(never ``*``) is pinned by test_security_boundary's embed-host tests.
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from django.test import tag
from django.utils import timezone
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker.models import AppInstall
from broker.tests.base import make_install, manifest, open_to_guests, reset_broker, supervisor_runs_installs
from tests.selenium_helpers import SeleniumTestCase, wait_for_paint

PAGE = (b"<!doctype html><title>Notes</title><p>Notes</p><script>"
        b"window.got = [];"
        b"addEventListener('message', e => got.push({origin: e.origin, data: e.data}));"
        b"</script>")


class _Notes(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(PAGE)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(PAGE)

    def log_message(self, *args):
        pass


@tag("selenium")
class SaverMessageBrowserTest(SeleniumTestCase):
    FRAME = (By.ID, "bdh-app-frame")

    def setUp(self):
        super().setUp()
        self.app = ThreadingHTTPServer(("127.0.0.1", 0), _Notes)
        threading.Thread(target=self.app.serve_forever, daemon=True).start()
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        port = self.app.server_address[1]
        make_install("notes", port=port, upstream=f"http://127.0.0.1:{port}", manifest=manifest(id="notes"),
                     runtime=AppInstall.CONTAINER, version="1.0.0", manifest_fetched_at=timezone.now())
        reset_broker()
        self.addCleanup(reset_broker)
        supervisor_runs_installs(self)
        open_to_guests(self, "notes")
        self.browser.get("about:blank")

    def got(self):
        """What the app page has been sent so far."""
        b = self.browser
        b.switch_to.frame(b.find_element(*self.FRAME))
        try:
            return b.execute_script("return window.got")
        finally:
            b.switch_to.default_content()

    def saver(self, call):
        self.browser.execute_script(f"window.BDHSaver.{call}()")

    def settle(self):
        """Let any message already posted land."""
        self.browser.execute_async_script("setTimeout(arguments[arguments.length - 1], 500)")

    def test_app_is_told_when_the_saver_starts_and_ends(self):
        b = self.browser
        b.get(f"{self.live_server_url}/apps/notes/")
        wait_for_paint(b)
        WebDriverWait(b, 10).until(EC.presence_of_element_located(self.FRAME))
        WebDriverWait(b, 10).until(lambda d: self.got() is not None)
        hub = self.live_server_url

        self.saver("hide")                                   # not up: nothing to end
        self.saver("wake")
        self.settle()
        self.assertEqual(self.got(), [])

        self.saver("show")
        WebDriverWait(b, 20).until(lambda d: self.got())
        self.assertEqual(self.got(), [{"origin": hub, "data": {"bdh": 1, "type": "screensaver", "on": True}}])
        self.assertTrue(b.execute_script("return window.BDHSaver.isUp()"))

        self.saver("hide")
        WebDriverWait(b, 10).until(lambda d: len(self.got()) == 2)
        self.saver("hide")                                   # already down: said once
        self.saver("wake")
        self.settle()
        self.assertEqual(self.got()[1:], [{"origin": hub, "data": {"bdh": 1, "type": "screensaver", "on": False}}])
