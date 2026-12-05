"""Share attachments in a real browser (#470, T15 and T16).

The hub's own ``/apps/calendar/`` shell frames a stand-in Calendar on its own
port, exactly as in production, and that page shows a poster from
``<hub>/apps/_share/<sha>``. Loads are ordinary navigations in one Chrome
profile: no reload, no cache flags. A middleware records what the hub was
asked (``If-None-Match``) and what it answered.
"""
import io
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from django.conf import settings
from django.contrib.auth.models import User
from django.test import override_settings, tag
from django.utils import timezone
from PIL import Image
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker import shares
from broker.models import AppInstall, ShareGrant, ShareRevision
from broker.tests.base import make_install, manifest, reset_broker, supervisor_runs_installs
from hub import guest_access
from hub_settings.models import GuestShares
from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

EVENTS = {"name": "events", "type": "text/calendar", "title": "Sun Peaks events"}
ICS = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
SEEN = []


class RecordShareRequests:
    """Test-only: notes each ``/apps/_share/`` request and the hub's answer."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        resp = self.get_response(request)
        if request.path.startswith("/apps/_share/"):
            SEEN.append((request.headers.get("If-None-Match"), resp.status_code, resp.get("Cache-Control")))
        return resp


def png(color):
    out = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(out, "PNG")
    return out.getvalue()


def set_shared(*ids):
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(ids), "revision": 1})
    guest_access.invalidate()


class _Calendar(BaseHTTPRequestHandler):
    poster = ""

    def do_GET(self):
        body = (f"<!doctype html><title>Calendar</title><p>Poster</p>"
                f"<img id=poster alt=poster src=\"{self.poster}\">").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@tag("selenium")
@override_settings(MIDDLEWARE=["broker.tests.test_share_blob_selenium.RecordShareRequests", *settings.MIDDLEWARE])
class ShareBlobBrowserTest(SeleniumTestCase):
    FRAME = (By.ID, "bdh-app-frame")

    def setUp(self):
        super().setUp()
        SEEN.clear()
        handler = type("Calendar", (_Calendar,), {})
        self.app = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.app.serve_forever, daemon=True).start()
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        port = self.app.server_address[1]
        common = {"runtime": AppInstall.CONTAINER, "version": "1.2.0", "manifest_fetched_at": timezone.now()}
        make_install("calendar", port=port, upstream=f"http://127.0.0.1:{port}",
                     manifest=manifest(id="calendar"), **common)
        make_install("sunpeaks", manifest=manifest(id="sunpeaks", shares=[EVENTS]), **common)
        reset_broker()
        self.addCleanup(reset_broker)
        supervisor_runs_installs(self)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        set_shared("calendar")                               # the shell stays available to guests throughout
        self.handler = handler
        User.objects.create_user("stefan", password="testpassword", is_staff=True)
        # A fresh start for this test's cookies (the browser is shared by the class).
        self.browser.get(self.live_server_url + "/accounts/login/")
        self.browser.delete_all_cookies()

    def publish(self, color):
        sha = shares.put_blob("sunpeaks", "image/png", png(color))
        main = shares.put_blob("sunpeaks", "text/calendar", ICS)
        latest = shares.latest("sunpeaks", "events")
        ShareRevision.objects.create(provider="sunpeaks", name="events", revision=(latest.revision if latest else 0) + 1,
                                     main_sha=shares.ShareBlob.objects.get(owner="sunpeaks", sha256=main),
                                     attachments={"poster.png": sha})
        self.handler.poster = f"{self.live_server_url}/apps/_share/{sha}"
        return sha

    def open_calendar(self):
        """Hub shell -> app-port iframe -> poster. Returns the poster's naturalWidth."""
        browser = self.browser
        browser.get(f"{self.live_server_url}/apps/calendar/")
        wait_for_paint(browser)
        frame = WebDriverWait(browser, 10).until(EC.presence_of_element_located(self.FRAME))
        browser.switch_to.frame(frame)
        try:
            WebDriverWait(browser, 10).until(lambda b: b.execute_script(
                "var i = document.getElementById('poster'); return !!i && i.complete;"))
            return browser.execute_script("return document.getElementById('poster').naturalWidth")
        finally:
            browser.switch_to.default_content()

    def leave(self):
        self.browser.get("about:blank")

    def test_t15_guest_copy_is_revalidated_and_denied_after_revoke(self):
        sha = self.publish((200, 30, 30))
        ShareGrant.objects.create(consumer="calendar", provider="sunpeaks", name="events")
        # An anonymous guest primes the cache through the publish exception.
        self.assertEqual(self.open_calendar(), 40)
        self.assertEqual(SEEN, [(None, 200, "private, no-cache")])
        # Revoke the attachment's guest access only: Calendar stays shared.
        self.leave()
        ShareGrant.objects.filter(consumer="calendar").delete()
        self.assertEqual(self.open_calendar(), 0)
        self.assertIn((f'"{sha}"', 404, "private, no-store"), SEEN[1:],
                      "the browser asked again with its ETag and the hub said no")
        self.assertTrue(self.browser.find_elements(*self.FRAME))       # the shell itself still loads

    def test_t15_unchanged_copy_is_revalidated_with_a_304(self):
        sha = self.publish((30, 200, 30))
        set_shared("calendar", "sunpeaks")
        self.assertEqual(self.open_calendar(), 40)
        self.leave()
        self.assertEqual(self.open_calendar(), 40)
        self.assertEqual(SEEN[0], (None, 200, "private, no-cache"))
        self.assertIn((f'"{sha}"', 304, "private, no-cache"), SEEN[1:])

    def test_t16_admin_only_image_needs_the_hub_session(self):
        self.publish((30, 30, 200))                          # sunpeaks hidden, no grant to Calendar
        self.assertEqual(self.open_calendar(), 0)             # the guest gets the shell, not the image
        self.assertTrue(self.browser.find_elements(*self.FRAME))
        self.assertEqual(SEEN[-1][1:], (404, "private, no-store"))
        login_via_browser(self.browser, self.live_server_url, "stefan")
        self.assertEqual(self.open_calendar(), 40)            # the iframe's request carries the hub session
        self.assertEqual(SEEN[-1], (None, 200, "private, no-store"))
        # Signed out again: nothing was kept, so the browser asks and is refused.
        self.leave()
        self.browser.get(self.live_server_url + "/accounts/login/")
        self.browser.delete_cookie("sessionid")
        before = len(SEEN)
        self.assertEqual(self.open_calendar(), 0)
        self.assertEqual(SEEN[before:], [(None, 404, "private, no-store")])
