import asyncio
import importlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from asgiref.sync import async_to_sync
from bdh_sdk import ha
from bdh_sdk.alerts import Alert, dismiss, push
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, tag
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from broker.tests.base import make_install, open_to_guests, reset_broker
from hub import alerts
from tests.selenium_helpers import SeleniumTestCase, wait_for_paint

HEADERS = [(b"origin", b"http://testserver"), (b"host", b"testserver")]


def doorbell(**kw):
    return Alert(**{"app": "cameras", "key": "doorbell:front", "title": "Front door",
                    "embed_url": "/cameras/popup/front/", "ttl": 45, **kw})


class AlertSocketTests(SimpleTestCase):
    def setUp(self):
        import BlackDiamondHub.asgi as asgi

        open_to_guests(self)

        self.application = importlib.reload(asgi).application
        self.addCleanup(setattr, alerts, "_loop", None)

    def test_push_from_another_thread_reaches_connected_screens(self):
        async def run():
            screens = [WebsocketCommunicator(self.application, "/ws/hub/alerts/", headers=HEADERS)
                       for _ in range(2)]
            for comm in screens:
                connected, _ = await comm.connect()
                self.assertTrue(connected)
            # Apps push from their own worker threads, not the server loop.
            await asyncio.to_thread(push, doorbell(body="Someone is at the door"))
            received = [await comm.receive_json_from(timeout=2) for comm in screens]
            for comm in screens:
                await comm.disconnect()
            return received

        for msg in async_to_sync(run)():
            self.assertRegex(msg.pop("id"), r"^[0-9a-f]{32}$")
            self.assertEqual(msg, {"guest_ok": False,
                "type": "alert", "app": "cameras", "key": "doorbell:front", "title": "Front door",
                "body": "Someone is at the door", "embed_url": "/cameras/popup/front/",
                "ttl": 45, "wake": True, "sound": None, "speak": "", "resound": False,
                "admins_only": False, "message": "", "tone": "",
            })

    def test_dismiss_reaches_connected_screens(self):
        async def run():
            comm = WebsocketCommunicator(self.application, "/ws/hub/alerts/", headers=HEADERS)
            await comm.connect()
            # A screen only hears dismisses for alerts it was shown (#469).
            await asyncio.to_thread(push, Alert(app="timers", key="timer:3", title="Pasta", embed_url="/apps/timers/_bare/"))
            await comm.receive_json_from(timeout=2)
            await asyncio.to_thread(dismiss, "timers", "timer:3")
            msg = await comm.receive_json_from(timeout=2)
            await comm.disconnect()
            return msg

        self.assertEqual(async_to_sync(run)(), {"type": "dismiss", "app": "timers", "key": "timer:3"})

    def test_push_with_no_screens_connected_is_dropped(self):
        alerts._loop = None
        with mock.patch("hub.alerts.asyncio.run_coroutine_threadsafe") as send:
            push(doorbell())
        send.assert_not_called()

    def test_a_numbered_sync_gets_its_number_back(self):
        """#606: the page checks a queued pop-up with a numbered sync and paints it only on that
        number's answer; a plain sync, or a number that isn't a sane int, gets an unnumbered reply."""
        async def run():
            comm = WebsocketCommunicator(self.application, "/ws/hub/alerts/", headers=HEADERS)
            await comm.connect()
            await asyncio.to_thread(push, doorbell())
            alert = await comm.receive_json_from(timeout=2)
            replies = []
            for seq in (7, None, True, 0, -1, 2 ** 31, "7", 1.5):
                msg = {"type": "sync", "ids": [alert["id"], "gone"]}
                if seq is not None:
                    msg["seq"] = seq
                await comm.send_json_to(msg)
                replies.append(await comm.receive_json_from(timeout=2))
            await comm.disconnect()
            return replies

        replies = async_to_sync(run)()
        self.assertEqual(replies[0], {"type": "clear", "ids": ["gone"], "reply": True, "seq": 7})
        for reply in replies[1:]:
            self.assertEqual(reply, {"type": "clear", "ids": ["gone"], "reply": True})


class AdminsOnlyAlertTests(TransactionTestCase):
    """A guest screen (not signed in, or signed in without staff) never gets an
    admins_only alert; an admin screen does until it signs out."""

    def setUp(self):
        import BlackDiamondHub.asgi as asgi

        open_to_guests(self)
        self.application = importlib.reload(asgi).application
        self.addCleanup(setattr, alerts, "_loop", None)
        self.clients = []

    def signed_in(self, user):
        """Headers for a screen signed in as ``user`` (log in outside the event loop)."""
        client = Client()
        client.force_login(user)
        self.clients.append(client)
        cookie = f"{settings.SESSION_COOKIE_NAME}={client.session.session_key}"
        return [*HEADERS, (b"cookie", cookie.encode())]

    def screen(self, headers=HEADERS):
        return WebsocketCommunicator(self.application, "/ws/hub/alerts/", headers=headers)

    def test_only_signed_in_admins_get_admins_only_alerts(self):
        admin = self.signed_in(User.objects.create_user("admin", is_staff=True))
        member = self.signed_in(User.objects.create_user("member"))

        async def run():
            guest, plain, staff = self.screen(), self.screen(member), self.screen(admin)
            for comm in (guest, plain, staff):
                self.assertTrue((await comm.connect())[0])
            await asyncio.to_thread(push, doorbell(key="doorbell:hidden", admins_only=True))
            await asyncio.to_thread(push, doorbell(key="doorbell:front"))
            got = {name: await comm.receive_json_from(timeout=2)
                   for name, comm in (("guest", guest), ("plain", plain), ("staff", staff))}
            got["staff2"] = await staff.receive_json_from(timeout=2)
            for comm in (guest, plain, staff):
                self.assertTrue(await comm.receive_nothing(timeout=0.2))
                await comm.disconnect()
            return got

        got = async_to_sync(run)()
        self.assertEqual(got["guest"]["key"], "doorbell:front")
        self.assertEqual(got["plain"]["key"], "doorbell:front")
        self.assertEqual([got["staff"]["key"], got["staff2"]["key"]],
                         ["doorbell:hidden", "doorbell:front"])

    def test_a_screen_that_signed_out_is_a_guest(self):
        admin = self.signed_in(User.objects.create_user("admin", is_staff=True))

        async def run():
            staff = self.screen(admin)
            self.assertTrue((await staff.connect())[0])
            await database_sync_to_async(self.clients[-1].logout)()
            await asyncio.to_thread(push, doorbell(key="doorbell:hidden", admins_only=True))
            nothing = await staff.receive_nothing(timeout=0.5)
            await staff.disconnect()
            return nothing

        self.assertTrue(async_to_sync(run)())


class AlertTestHookTests(TestCase):
    def test_requires_staff(self):
        self.client.force_login(User.objects.create_user("guest"))
        with mock.patch("bdh_sdk.alerts.push") as sent:
            response = self.client.get("/hub/api/alerts/test/")
        self.assertEqual(response.status_code, 302)
        sent.assert_not_called()

    def test_staff_can_push_a_sample(self):
        self.client.force_login(User.objects.create_user("admin", is_staff=True))
        with mock.patch("bdh_sdk.alerts.push") as sent:
            response = self.client.get("/hub/api/alerts/test/?ttl=10")
        self.assertEqual(response.json(), {"ok": True})
        alert = sent.call_args.args[0]
        self.assertEqual((alert.key, alert.ttl, alert.embed_url),
                         ("hub:test", 10, "/hub/api/alerts/sample/"))
        self.assertEqual(self.client.get(alert.embed_url).status_code, 200)

    def test_rejects_an_off_site_embed(self):
        self.client.force_login(User.objects.create_user("admin", is_staff=True))
        response = self.client.get("/hub/api/alerts/test/?embed=//evil.example/")
        self.assertEqual(response.status_code, 400)


class TtsTests(TestCase):
    @mock.patch("bdh_sdk.speakers.tts_audio", return_value=(b"ID3audio", "audio/mpeg"))
    def test_serves_spoken_audio(self, tts_audio):
        response = self.client.get("/hub/api/tts/", {"text": "Egg timer has expired"})
        self.assertEqual((response.status_code, response["Content-Type"], response.content),
                         (200, "audio/mpeg", b"ID3audio"))
        self.assertIn("max-age", response["Cache-Control"])
        tts_audio.assert_called_once_with("Egg timer has expired", voice=None)

    def test_bad_text_or_ha_down(self):
        self.assertEqual(self.client.get("/hub/api/tts/", {"text": "x" * 301}).status_code, 400)
        with mock.patch("bdh_sdk.speakers.tts_audio", side_effect=ha.HAError("down")):
            self.assertEqual(self.client.get("/hub/api/tts/", {"text": "hi"}).status_code, 502)

    def test_chime_joined_in_front_of_the_speech(self):
        from hub_settings.speakers import audio, chime_bytes

        speech = b"\xff\xf3\x84\xc0" + bytes(188)  # one 24 kHz mono MP3 frame, like Azure/Google speech
        with mock.patch("bdh_sdk.speakers.tts_audio", return_value=(speech * 50, "audio/mpeg")) as tts_audio:
            joined = self.client.get("/hub/api/tts/", {"text": "Dinner is ready", "chime": "westminster"})
            again = self.client.get("/hub/api/tts/", {"text": "Dinner is ready", "chime": "kalimba"})
            plain = [self.client.get("/hub/api/tts/", {"text": "Dinner is ready", "chime": c}).content
                     for c in ("none", "silent", "")]
        self.assertEqual((joined.status_code, joined["Content-Type"]), (200, "audio/mpeg"))
        self.assertIn("max-age=86400", joined["Cache-Control"])
        chime = audio.parse_mp3(chime_bytes("westminster"))
        self.assertTrue(joined.content.startswith(chime.frames))
        self.assertTrue(joined.content.endswith(speech * 50))
        self.assertGreater(audio.parse_mp3(joined.content).duration, chime.duration + 1)
        self.assertNotEqual(joined.content, again.content)  # each chime is its own clip
        self.assertEqual(plain, [speech * 50] * 3)
        self.assertEqual(tts_audio.call_count, 5)

    def test_chime_alone_and_unknown_chime(self):
        with mock.patch("bdh_sdk.speakers.tts_audio") as tts_audio:
            alone = self.client.get("/hub/api/tts/", {"chime": "soft-bell"})
            bad = self.client.get("/hub/api/tts/", {"text": "hi", "chime": "air-horn"})
        from hub_settings.speakers import chime_bytes

        self.assertEqual((alone.status_code, alone["Content-Type"], alone.content),
                         (200, "audio/mpeg", chime_bytes("soft-bell")))
        self.assertIn("max-age", alone["Cache-Control"])
        self.assertEqual(bad.status_code, 400)
        tts_audio.assert_not_called()


@tag("selenium")
class AlertKeepOpenTest(SeleniumTestCase):
    SHOWN = (By.CSS_SELECTOR, ".hub-alert.on")

    def show(self, ttl):
        self.browser.execute_script(
            "BDHAlerts.show({key: 'k', title: 'Door', embed_url: '/hub/api/alerts/sample/',"
            " ttl: arguments[0]})", ttl)

    def test_keep_open_stops_the_countdown_until_closed(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        self.show(1)
        keep = WebDriverWait(browser, 5).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, ".hub-alert-keep")))
        keep.click()
        self.assertEqual(keep.get_attribute("aria-pressed"), "true")
        self.show(1)  # a repeat (another ring) must not restart the countdown
        time.sleep(2)
        self.assertTrue(browser.find_elements(*self.SHOWN))

        browser.find_element(By.CSS_SELECTOR, ".hub-alert-close").click()
        WebDriverWait(browser, 5).until(EC.invisibility_of_element_located(self.SHOWN))
        self.show(1)  # a fresh alert counts down again
        self.assertEqual(keep.get_attribute("aria-pressed"), "false")
        WebDriverWait(browser, 5).until(EC.invisibility_of_element_located(self.SHOWN))

    def bar_scale(self):
        return self.browser.execute_script(
            "return new DOMMatrix(getComputedStyle("
            "document.querySelector('.hub-alert-bar span')).transform).a")

    def test_repeat_with_the_same_end_keeps_the_countdown(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        self.show(4)
        time.sleep(2)
        self.show(2)  # a timer's second chime: ends when the first countdown does
        self.assertLess(self.bar_scale(), 0.75)
        self.show(10)  # a later end (another doorbell ring) refills the bar
        time.sleep(0.2)
        self.assertGreater(self.bar_scale(), 0.9)

    def test_overlay_does_not_filter_the_live_feed(self):
        # A backdrop-filter over the alert's iframe kept the kiosk from decoding
        # the doorbell's WebRTC video, leaving a black frame until MSE took over.
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        self.show(5)
        WebDriverWait(browser, 5).until(EC.visibility_of_element_located(self.SHOWN))
        filters = browser.execute_script(
            "return [...document.querySelectorAll('.hub-alert, .hub-alert *')].map(e => {"
            " const s = getComputedStyle(e); return [s.backdropFilter, s.webkitBackdropFilter, s.filter]; })"
            ".flat().filter(v => v && v !== 'none')")
        self.assertEqual(filters, [])


@tag("selenium")
class TextOnlyAlertTest(SeleniumTestCase):
    """A text-only pop-up (Alert.message): drawn by the hub, 15 s and no hold."""
    SHOWN = (By.CSS_SELECTOR, ".hub-alert.on")

    def show(self, **kw):
        self.browser.execute_script(
            "BDHAlerts.show(Object.assign({app: 'smarthq', key: 'done:A1', title: 'Laundry done',"
            " body: 'BDL Left · finished at 3:32 PM', message: 'The laundry cycle has completed.',"
            " embed_url: '', ttl: 15}, arguments[0]))", kw)

    def test_closes_after_its_15_seconds_and_cannot_be_kept(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        self.show()
        WebDriverWait(browser, 5).until(EC.visibility_of_element_located(self.SHOWN))
        started = time.monotonic()
        self.assertEqual(browser.find_elements(By.CSS_SELECTOR, ".hub-alert-frame iframe"), [])
        self.assertFalse(browser.find_element(By.CSS_SELECTOR, ".hub-alert-keep").is_displayed())
        self.assertEqual(browser.find_element(By.CSS_SELECTOR, ".hub-alert-message").text,
                         "The laundry cycle has completed.")
        browser.execute_script("BDHAlerts.keepOpen()")  # no effect on a text-only pop-up
        time.sleep(max(0, 14 - (time.monotonic() - started)))
        self.assertTrue(browser.find_elements(*self.SHOWN), "closed before 14 s")
        WebDriverWait(browser, 3).until(EC.invisibility_of_element_located(self.SHOWN))
        self.assertLess(time.monotonic() - started, 16.5)

    def test_message_is_text_and_dismiss_closes(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        self.show(message="<img src=x onerror=\"window.pwned=1\">", tone="warn")
        WebDriverWait(browser, 5).until(EC.visibility_of_element_located(self.SHOWN))
        msg = browser.find_element(By.CSS_SELECTOR, ".hub-alert-message")
        self.assertEqual(msg.text, "<img src=x onerror=\"window.pwned=1\">")
        self.assertEqual(browser.find_elements(By.CSS_SELECTOR, ".hub-alert-message *"), [])
        self.assertIsNone(browser.execute_script("return window.pwned"))
        self.assertEqual(msg.value_of_css_property("color"), "rgba(252, 211, 77, 1)")
        self.assertIn("fa-triangle-exclamation",
                      browser.find_element(By.CSS_SELECTOR, ".hub-alert-glyph").get_attribute("class"))
        dismiss = browser.find_element(By.CSS_SELECTOR, ".hub-alert-dismiss")
        self.assertGreaterEqual(dismiss.size["height"], 48)
        dismiss.click()
        WebDriverWait(browser, 5).until(EC.invisibility_of_element_located(self.SHOWN))


@tag("selenium")
class ScreenChimeTest(SeleniumTestCase):
    """Screens play the speakers' chime MP3s: one joined clip for chime + speech."""

    def test_built_in_chimes_fetch_the_hub_mp3(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        urls = browser.execute_script("""
            const urls = [];
            window.Audio = function (src) {
                urls.push(decodeURIComponent(src).replace(/\\+/g, ' '));
                return {play: () => Promise.resolve(), pause() {}, load() {}, removeAttribute() {},
                        getAttribute: () => src};
            };
            BDHChimes.say('Dinner is ready', 'westminster', .5);
            BDHChimes.say('Dinner is ready', null, .5);
            BDHChimes.play('kalimba', .5);
            BDHChimes.play('none', .5);
            BDHChimes.play('air-horn', .5);
            BDHChimes.say('Dinner is ready', 'none', .5);
            BDHChimes.say('Dinner is ready', '/media/door.mp3', .5);
            return urls;""")
        self.assertEqual(urls, [
            "/hub/api/tts/?text=Dinner is ready&chime=westminster",
            "/hub/api/tts/?text=Dinner is ready&chime=ding-dong",
            "/hub/api/tts/?chime=kalimba",
            "/hub/api/tts/?text=Dinner is ready",
            "/hub/api/tts/?text=Dinner is ready",
            "/media/door.mp3",
        ])
        clip = self.client.get("/hub/api/tts/?chime=kalimba")
        self.assertEqual((clip.status_code, clip["Content-Type"]), (200, "audio/mpeg"))


@tag("selenium")
class AlertBlocksUpdateReloadTest(SeleniumTestCase):
    """A hub update must not reload the display away from a pop-up (doorbell, 2026-11-25)."""

    def test_update_reload_waits_for_the_alert_to_close(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        idle = "return bdhClock.canReload(Date.now() + 120000)"
        self.assertTrue(browser.execute_script(idle))
        browser.execute_script(
            "BDHAlerts.show({key: 'k', title: 'Door', embed_url: '/hub/api/alerts/sample/', ttl: 60})")
        self.assertFalse(browser.execute_script(idle))
        browser.execute_script("BDHAlerts.close()")
        self.assertTrue(browser.execute_script(idle))


@tag("selenium")
class AlertHoldTest(SeleniumTestCase):
    """The alert's own iframe can hold it open (doorbell mic on), release it, or hang up."""
    SHOWN = (By.CSS_SELECTOR, ".hub-alert.on")

    def post_from_frame(self, cmd):
        browser = self.browser
        browser.switch_to.frame(browser.find_element(By.CSS_SELECTOR, ".hub-alert-frame iframe"))
        browser.execute_script("parent.postMessage({bdhAlert: arguments[0]}, '*')", cmd)
        browser.switch_to.default_content()

    def open_alert(self, ttl):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        browser.execute_script(
            "BDHAlerts.show({key: 'k', title: 'Door', embed_url: '/hub/api/alerts/sample/',"
            " ttl: arguments[0]})", ttl)
        WebDriverWait(browser, 5).until(EC.presence_of_element_located(self.SHOWN))

    def test_hold_keeps_it_open_and_release_resumes_the_countdown(self):
        self.open_alert(2)
        self.post_from_frame("hold")
        self.browser.execute_script(
            "BDHAlerts.show({key: 'k', title: 'Door', embed_url: '/hub/api/alerts/sample/', ttl: 1})")
        time.sleep(3)  # past both the ttl and a repeat's ttl
        self.assertTrue(self.browser.find_elements(*self.SHOWN))
        self.post_from_frame("release")
        time.sleep(1)
        self.assertTrue(self.browser.find_elements(*self.SHOWN))  # grace period, not instant close
        self.assertGreater(self.browser.execute_script(
            "return new DOMMatrix(getComputedStyle("
            "document.querySelector('.hub-alert-bar span')).transform).a"), 0.9)

    def test_hangup_closes_and_only_the_alert_frame_is_obeyed(self):
        self.open_alert(30)
        self.browser.execute_script("window.postMessage({bdhAlert: 'hangup'}, '*')")
        time.sleep(0.5)
        self.assertTrue(self.browser.find_elements(*self.SHOWN))
        self.post_from_frame("hangup")
        WebDriverWait(self.browser, 5).until(EC.invisibility_of_element_located(self.SHOWN))


@tag("selenium")
class AlertQueueTest(SeleniumTestCase):
    """#606 in a real browser: a held doorbell call is never replaced by another app's pop-up;
    that one waits and shows after the hangup, for what's left of its time."""
    SHOWN = (By.CSS_SELECTOR, ".hub-alert.on")

    def setUp(self):
        super().setUp()
        self.browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(self.browser)

    def show(self, app, key, title, ttl):
        self.browser.execute_script(
            "BDHAlerts.show({app: arguments[0], key: arguments[1], title: arguments[2],"
            " embed_url: '/hub/api/alerts/sample/', ttl: arguments[3]})", app, key, title, ttl)

    def title(self):
        return self.browser.execute_script(
            "return BDHAlerts.isOpen() ? document.querySelector('.hub-alert-title').textContent : null")

    def post_from_frame(self, cmd):
        AlertHoldTest.post_from_frame(self, cmd)

    def held_call(self):
        self.show("cameras", "doorbell:front", "Front door", 30)
        WebDriverWait(self.browser, 5).until(EC.presence_of_element_located(self.SHOWN))
        self.post_from_frame("hold")

    def test_a_held_call_survives_a_door_alert_and_its_repeat(self):
        self.held_call()
        self.show("door_watch", "front", "Front door open", 30)
        self.show("door_watch", "front", "Front door open", 30)
        time.sleep(0.5)
        self.assertEqual(self.title(), "Front door")
        self.post_from_frame("hangup")
        WebDriverWait(self.browser, 5).until(lambda d: self.title() == "Front door open")
        self.browser.execute_script("BDHAlerts.close()")
        time.sleep(1.5)  # the repeat was the same entry: nothing else waits
        self.assertIsNone(self.title())

    def test_a_queued_timer_shows_only_its_remaining_time(self):
        self.held_call()
        self.show("timers", "timer:1", "Pasta", 20)
        time.sleep(3)
        self.post_from_frame("hangup")
        WebDriverWait(self.browser, 5).until(lambda d: self.title() == "Pasta")
        bar = self.browser.execute_script("return document.querySelector('.hub-alert-bar span').style.transition")
        self.assertIn(bar, ("transform 16s linear", "transform 17s linear"))

    def test_an_expired_timer_is_not_replayed(self):
        self.held_call()
        self.show("timers", "timer:1", "Pasta", 2)
        time.sleep(3)
        self.post_from_frame("hangup")
        time.sleep(2)
        self.assertIsNone(self.title())

    def test_a_kept_and_held_call_that_releases_keeps_the_queue_waiting(self):
        self.held_call()
        self.browser.execute_script("BDHAlerts.keepOpen()")
        self.show("door_watch", "front", "Front door open", 60)
        self.post_from_frame("release")
        time.sleep(2)
        self.assertEqual(self.title(), "Front door")
        self.browser.execute_script("BDHAlerts.close()")
        WebDriverWait(self.browser, 5).until(lambda d: self.title() == "Front door open")


class _PopupPage(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<!doctype html><title>Pop-up</title><p id=pop>pop-up</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@tag("selenium")
class AlertHoldThroughAppFrameTest(SeleniumTestCase):
    """The real path: an app's pop-up runs on the app's own origin inside the hub's
    /_bare/ page inside the alert overlay, so its hold has to cross both frames."""
    SHOWN = (By.CSS_SELECTOR, ".hub-alert.on")

    def setUp(self):
        super().setUp()
        self.app = ThreadingHTTPServer(("127.0.0.1", 0), _PopupPage)
        threading.Thread(target=self.app.serve_forever, daemon=True).start()
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)
        port = self.app.server_address[1]
        make_install(port=port, upstream=f"http://127.0.0.1:{port}")
        reset_broker()
        self.addCleanup(reset_broker)
        open_to_guests(self)

    def show(self, ttl):
        self.browser.execute_script(
            "BDHAlerts.show({key: 'k', title: 'Door', embed_url: '/apps/cams/_bare/cameras/popup/1/',"
            " ttl: arguments[0]})", ttl)

    def post_from_app(self, cmd):
        browser = self.browser
        wait = WebDriverWait(browser, 10)
        wait.until(EC.frame_to_be_available_and_switch_to_it((By.CSS_SELECTOR, ".hub-alert-frame iframe")))
        wait.until(EC.frame_to_be_available_and_switch_to_it((By.ID, "bdh-app-frame")))
        wait.until(EC.presence_of_element_located((By.ID, "pop")))
        browser.execute_script("parent.postMessage({bdh: 1, type: 'alert', cmd: arguments[0]}, '*')", cmd)
        browser.switch_to.default_content()

    def test_app_popup_holds_and_hangs_up_the_alert(self):
        browser = self.browser
        browser.get(f"{self.live_server_url}/accounts/login/")
        wait_for_paint(browser)
        self.show(3)
        self.post_from_app("hold")
        time.sleep(4)  # past the ttl
        self.assertTrue(browser.find_elements(*self.SHOWN))
        self.post_from_app("hangup")
        WebDriverWait(browser, 5).until(EC.invisibility_of_element_located(self.SHOWN))

class AlertsJsPathTests(SimpleTestCase):
    """alerts.js resolves each alert's page and refuses any that would move."""

    def setUp(self):
        import shutil

        if not shutil.which("node"):
            self.skipTest("node is not installed")

    def run_harness(self, messages):
        import json
        import subprocess
        from pathlib import Path

        here = Path(__file__).resolve()
        out = subprocess.run(["node", str(here.with_name("alerts_harness.js")),
                              str(here.parents[1] / "static" / "hub" / "alerts.js")],
                             input=json.dumps(messages), capture_output=True, text=True, timeout=30, check=True)
        return json.loads(out.stdout)

    def shown(self, messages):
        return self.run_harness(messages)["src"]

    def test_editing_hears_of_an_alert_before_its_frame_and_after_it_closes(self):
        # Home screen editing saves and steps aside on bdh:alert-show, so it
        # has to come before the pop-up paints; bdh:alert-close after it goes.
        msgs = [{"type": "alert", "app": "cams", "key": "k1", "title": "t", "embed_url": "/apps/cams/_bare/door/"}]
        log = self.run_harness(msgs)["log"]
        self.assertEqual(log, ["bdh:alert-show", "frame", "bdh:alert-close"])

    def test_hostile_pages_never_open(self):
        from broker.tests.test_paths import HOSTILE

        bad = ["/apps/cams/_bare" + p for p in HOSTILE if isinstance(p, str) and len(p) < 512] + [
            "/../settings/", "/%2e%2e/settings/", "//evil.example/", "/\\evil.example", "http://evil.example/",
            "javascript:alert(1)", "/\tsettings/", "/apps/wifi/_bare/x", "/apps/cams/x", "/apps/cams/_raw/x",
            "/apps/cams/_bare/..%2f..%2fsettings/", "/apps/_nav/"]
        good = ["/apps/cams/_bare/door/", "/apps/cams/_bare/x?a=1&b=two", "/hub/alerts/sample/"]
        msgs = [{"type": "alert", "app": "cams", "key": f"k{i}", "title": "t", "embed_url": p}
                for i, p in enumerate(good + bad)]
        results = self.shown(msgs)
        self.assertEqual(results[:len(good)], good)
        for path, src in zip(bad, results[len(good):]):
            self.assertIsNone(src, path)

    def test_text_only_alerts_open_without_a_frame(self):
        # A message and no embed_url: drawn by the hub, no iframe. A message
        # with an embed_url as well, an empty or over-long one, or a non-string
        # never opens (the broker refuses these too).
        ok = [{"message": "The laundry cycle has completed."}, {"message": "m", "tone": "warn"},
              {"message": "m", "tone": "evil"}, {"message": "x" * 400}, {"message": "m", "embed_url": ""}]
        bad = [{"message": "m", "embed_url": "/apps/cams/_bare/door/"}, {"message": ""}, {"message": "x" * 401},
               {"message": ["m"]}, {"message": {"toString": "x"}}, {"message": None}]
        msgs = [{"type": "alert", "app": "smarthq", "key": f"k{i}", "title": "t", **m}
                for i, m in enumerate(ok + bad)]
        results = self.shown(msgs)
        self.assertEqual(results, ["text"] * len(ok) + [None] * len(bad))
        # An app page alert as the SDK sends it (as_dict carries message "" and tone "") still opens.
        page = {"type": "alert", "app": "cams", "key": "d", "title": "t", "embed_url": "/apps/cams/_bare/door/",
                "message": "", "tone": ""}
        self.assertEqual(self.shown([page]), ["/apps/cams/_bare/door/"])
        self.assertEqual(Alert(app="smarthq", key="k", title="t", message="m").as_dict()["embed_url"], "")

    def test_the_message_limit_counts_characters_as_the_sdk_does(self):
        # Review A12: 400 code points, not UTF-16 units. A supplementary character (two units) at the boundary.
        from bdh_sdk import alerts as sdk_alerts

        at = "x" * 399 + "\U0001F9FA"  # 400 characters, 401 UTF-16 units
        over = "x" * 400 + "\U0001F9FA"
        Alert(app="smarthq", key="k", title="t", message=at)  # the SDK takes it
        with self.assertRaises(ValueError):
            Alert(app="smarthq", key="k", title="t", message=over)
        self.assertEqual(sdk_alerts.MAX_MESSAGE, 400)
        msgs = [{"type": "alert", "app": "smarthq", "key": f"k{i}", "title": "t", "message": m}
                for i, m in enumerate((at, over))]
        self.assertEqual(self.shown(msgs), ["text", None])

    def test_text_only_draws_with_text_content_and_fixed_tones(self):
        # The page never parses the message as markup, and an unknown tone gets the plain look.
        import json
        import subprocess
        from pathlib import Path

        here = Path(__file__).resolve()
        msgs = [{"type": "alert", "app": "smarthq", "key": "a", "title": "<b>t</b>", "tone": "warn",
                 "message": "<img src=x onerror=alert(1)>"},
                {"type": "alert", "app": "smarthq", "key": "b", "title": "t", "tone": "x\" onload=\"1",
                 "message": "m"}]
        out = subprocess.run(["node", str(here.with_name("alerts_text_harness.js")),
                              str(here.parents[1] / "static" / "hub" / "alerts.js")],
                             input=json.dumps(msgs), capture_output=True, text=True, timeout=30, check=True)
        shots = json.loads(out.stdout)
        self.assertEqual(shots[0]["message"], "<img src=x onerror=alert(1)>")
        self.assertEqual(shots[0]["glyph"], "hub-alert-glyph fas fa-triangle-exclamation")
        self.assertIn("tone-warn", shots[0]["classes"])
        self.assertIn("text-only", shots[0]["classes"])
        self.assertEqual(shots[0]["frames"], 0)
        self.assertEqual(shots[0]["ttl_ms"], 60000)
        self.assertEqual(shots[1]["glyph"], "hub-alert-glyph fas fa-bell")
        self.assertNotIn("tone-warn", shots[1]["classes"])
        # innerHTML is written once, by build(), with the fixed shell only.
        self.assertEqual(shots[1]["inner_html_writes"], 1)

class AlertQueueJsTests(SimpleTestCase):
    """#606: while a held or kept pop-up (a live doorbell call) is open, another app's pop-up waits in
    a queue instead of replacing it, and shows after, checked with the hub, silently and only for
    the time left on its ttl. Runs alerts.js under hub/tests/alerts_queue_harness.js."""

    CAM = "/apps/cameras/_bare/popup/front/"
    DOOR = "/apps/door_watch/_bare/popup/"
    TIMER = "/apps/timers/_bare/"
    TICKET = "A" * 20

    def setUp(self):
        import shutil

        if not shutil.which("node"):
            self.skipTest("node is not installed")

    def play(self, *steps):
        import json
        import subprocess
        from pathlib import Path

        here = Path(__file__).resolve()
        out = subprocess.run(["node", str(here.with_name("alerts_queue_harness.js")),
                              str(here.parents[1] / "static" / "hub" / "alerts.js")],
                             input=json.dumps([{"open": True}, *steps]), capture_output=True, text=True,
                             timeout=30, check=True)
        return {s["label"]: s for s in json.loads(out.stdout)}

    @staticmethod
    def checks(snap):
        """The numbered syncs (checks of a queued pop-up) sent before this snapshot."""
        return [(f["sock"], f["ids"]) for f in snap["sent"] if "seq" in f]

    def cam(self, id="c1", **kw):
        return {"recv": {"type": "alert", "app": "cameras", "key": "doorbell:front", "id": id,
                         "title": "Front door", "embed_url": self.CAM, "ttl": 45, **kw}}

    def door(self, id="d1", **kw):
        return {"recv": {"type": "alert", "app": "door_watch", "key": "front", "id": id,
                         "title": "Front door open", "embed_url": self.DOOR, "ttl": 20, **kw}}

    def timer(self, id="t1", ttl=20, **kw):
        return {"recv": {"type": "alert", "app": "timers", "key": "timer:1", "id": id,
                         "title": "Pasta", "embed_url": self.TIMER, "ttl": ttl, **kw}}

    def held_call(self):
        return [self.cam(), {"frame": "hold"}]

    def test_a_held_call_survives_a_door_alert_and_its_repeat(self):
        s = self.play(*self.held_call(), self.door("d1"), {"advance": 2000}, self.door("d2"),
                      {"snap": "held"}, {"frame": "hangup"}, {"snap": "checking"},
                      {"answer": []}, {"snap": "shown"})
        self.assertEqual((s["held"]["title"], s["held"]["held"]), ("Front door", True))
        self.assertEqual(self.checks(s["held"]), [])
        # Only the newest of the repeats is checked, then shown.
        self.assertFalse(s["checking"]["open"])
        self.assertEqual(self.checks(s["checking"]), [(0, ["d2"])])
        self.assertEqual((s["shown"]["title"], s["shown"]["src"], s["shown"]["ttl"]),
                         ("Front door open", self.DOOR, 20))
        # Visual only: it never plays its sound later (the call's chime is the only one).
        self.assertEqual(s["shown"]["sounds"], 1)

    def test_the_same_app_still_replaces_its_own_pop_up(self):
        s = self.play(*self.held_call(),
                      {"recv": {"type": "alert", "app": "cameras", "key": "doorbell:side", "id": "c2",
                                "title": "Side door", "embed_url": self.CAM, "ttl": 45}}, {"snap": "s"})
        self.assertEqual((s["s"]["title"], s["s"]["held"]), ("Side door", False))

    def test_keep_open_protects_like_a_hold(self):
        s = self.play(self.cam(), {"call": "keepOpen"}, self.door(), {"snap": "kept"},
                      {"call": "close"}, {"answer": []}, {"snap": "after"})
        self.assertEqual((s["kept"]["title"], s["kept"]["kept"]), ("Front door", True))
        self.assertEqual(s["after"]["title"], "Front door open")

    def test_a_kept_and_held_call_that_releases_stays_ahead_of_the_queue(self):
        s = self.play(self.cam(), {"call": "keepOpen"}, {"frame": "hold"}, self.door(ttl=90), {"frame": "release"},
                      {"advance": 40000}, {"snap": "released"}, {"call": "close"}, {"snap": "closed"})
        self.assertEqual((s["released"]["title"], s["released"]["kept"]), ("Front door", True))
        self.assertEqual(self.checks(s["released"]), [])
        self.assertEqual(self.checks(s["closed"]), [(0, ["d1"])])

    def test_a_valid_timer_shows_only_its_remaining_time(self):
        s = self.play(*self.held_call(), self.timer(ttl=20), {"advance": 3000}, {"frame": "hangup"},
                      {"answer": []}, {"snap": "s"})
        self.assertEqual((s["s"]["title"], s["s"]["ttl"], s["s"]["sounds"]), ("Pasta", 17, 1))

    def test_an_expired_timer_is_not_replayed(self):
        s = self.play(*self.held_call(), self.timer(ttl=20), {"advance": 25000}, {"frame": "hangup"},
                      {"advance": 3000}, {"snap": "s"})
        self.assertFalse(s["s"]["open"])
        self.assertEqual(self.checks(s["s"]), [])

    def test_an_acknowledged_timer_is_not_replayed(self):
        s = self.play(*self.held_call(), self.timer(),
                      {"recv": {"type": "dismiss", "app": "timers", "key": "timer:1"}},
                      {"frame": "hangup"}, {"advance": 3000}, {"snap": "s"})
        self.assertFalse(s["s"]["open"])
        self.assertEqual(self.checks(s["s"]), [])

    def test_a_revocation_or_sign_out_drops_a_queued_pop_up(self):
        s = self.play(*self.held_call(), self.door(), {"recv": {"type": "clear", "ids": ["d1"]}},
                      {"snap": "still"}, {"frame": "hangup"}, {"advance": 3000}, {"snap": "s"})
        self.assertEqual(s["still"]["title"], "Front door")
        self.assertFalse(s["s"]["open"])
        self.assertEqual(self.checks(s["s"]), [])

    def test_the_periodic_sync_asks_about_queued_pop_ups_too(self):
        s = self.play(*self.held_call(), self.door(ttl=60), self.timer(ttl=60), {"advance": 20000}, {"snap": "s"})
        syncs = [f["ids"] for f in s["s"]["sent"] if f["type"] == "sync" and "seq" not in f]
        self.assertEqual(syncs[-1], ["c1", "d1", "t1"])

    def test_the_newest_per_key_keeps_its_place_in_line(self):
        s = self.play(*self.held_call(), self.door("d1"), self.timer(), self.door("d2"), {"frame": "hangup"},
                      {"answer": []}, {"snap": "first"}, {"call": "close"}, {"snap": "second"})
        self.assertEqual(s["first"]["title"], "Front door open")
        self.assertEqual(self.checks(s["second"]), [(0, ["t1"])])

    def test_dismiss_or_revocation_while_its_check_is_pending(self):
        for revoke in ({"recv": {"type": "dismiss", "app": "door_watch", "key": "front"}},
                       {"recv": {"type": "clear", "ids": ["d1"]}},  # a sign-out's re-audit
                       None):
            with self.subTest(revoke=revoke):
                steps = [*self.held_call(), self.door(), {"frame": "hangup"}]
                steps += [revoke, {"answer": []}] if revoke else [{"answer": ["d1"]}]  # or the reply names it
                s = self.play(*steps, {"snap": "s"})
                self.assertFalse(s["s"]["open"])

    def test_a_plain_sync_reply_during_the_check_does_not_paint(self):
        s = self.play(*self.held_call(), self.door(), {"frame": "hangup"}, {"reply": []}, {"snap": "plain"},
                      {"answer": []}, {"snap": "answered"})
        self.assertFalse(s["plain"]["open"])
        self.assertEqual(s["answered"]["title"], "Front door open")

    def test_a_pop_up_that_arrives_during_the_check_wins(self):
        s = self.play(*self.held_call(), self.door(), {"frame": "hangup"}, self.cam("c2"), {"frame": "hold"},
                      {"answer": []}, {"snap": "call"}, {"frame": "hangup"}, {"answer": []}, {"snap": "door"})
        self.assertEqual((s["call"]["title"], s["call"]["held"]), ("Front door", True))
        self.assertEqual(s["door"]["title"], "Front door open")

    def test_a_reconnect_drops_the_old_check_and_asks_on_the_new_socket(self):
        s = self.play(*self.held_call(), self.door(), {"frame": "hangup"}, {"call": "reconnect"},
                      {"answer": [], "sock": 0}, {"snap": "old"}, {"open": True}, {"snap": "asked"},
                      {"answer": [], "sock": 1}, {"snap": "new"})
        self.assertFalse(s["old"]["open"])  # the old socket's answer doesn't count
        self.assertEqual(self.checks(s["asked"]), [(1, ["d1"])])
        self.assertEqual(s["new"]["title"], "Front door open")

    def test_after_a_reconnect_the_hubs_real_answer_keeps_the_old_alert_closed(self):
        """The new socket never delivered d1, so the real hub clears it in both the open's plain sync and
        the queue's check (hub/alerts.py _stale). It stays closed; a fresh alert on the new socket still
        waits behind a held call and drains after it."""
        s = self.play(*self.held_call(), self.door(ttl=90), {"frame": "hangup"}, {"call": "reconnect"},
                      {"open": True}, {"reply": ["d1"]}, {"answer": ["d1"], "sock": 1}, {"advance": 2000},
                      {"snap": "cleared"},
                      self.cam("c2"), {"frame": "hold"}, self.door("d3", ttl=90), {"frame": "hangup"},
                      {"answer": [], "sock": 1}, {"snap": "fresh"})
        self.assertFalse(s["cleared"]["open"])
        self.assertEqual(self.checks(s["cleared"]), [(0, ["d1"]), (1, ["d1"])])  # asked once per socket, no more
        self.assertEqual(self.checks(s["fresh"]), [(1, ["d3"])])
        self.assertEqual(s["fresh"]["title"], "Front door open")

    def test_a_socket_that_drops_mid_check_asks_again_once_back(self):
        s = self.play(*self.held_call(), self.door(), {"frame": "hangup"}, {"drop": True},
                      {"advance": 1000}, {"open": True}, {"answer": [], "sock": 1}, {"snap": "s"})
        self.assertEqual(self.checks(s["s"]), [(0, ["d1"]), (1, ["d1"])])
        self.assertEqual(s["s"]["title"], "Front door open")

    def test_an_unanswered_check_is_asked_again(self):
        s = self.play(*self.held_call(), self.door(ttl=60), {"frame": "hangup"}, {"advance": 11500},
                      {"snap": "s"})
        self.assertEqual(self.checks(s["s"]), [(0, ["d1"]), (0, ["d1"])])

    def assistant(self):
        return {"recv": {"type": "assist", "action": "show", "ticket": self.TICKET, "sid": "s1",
                         "title": "Assistant", "ttl": 120, "ticket_s": 30, "id": "as1"}}

    def test_a_queued_assistant_page_shows_while_its_ticket_is_good(self):
        s = self.play(*self.held_call(), self.assistant(), {"advance": 5000}, {"frame": "hangup"},
                      {"answer": []}, {"snap": "s"})
        self.assertEqual((s["s"]["title"], s["s"]["src"]), ("Assistant", f"/hub/api/assist/{self.TICKET}/"))

    def test_a_queued_assistant_page_is_dropped_when_its_ticket_or_conversation_ends(self):
        for end in ({"advance": 29000}, {"recv": {"type": "assist_end", "sid": "s1"}}):
            with self.subTest(end=end):
                s = self.play(*self.held_call(), self.assistant(), end, {"frame": "hangup"},
                              {"advance": 2000}, {"snap": "s"})
                self.assertFalse(s["s"]["open"])
                self.assertEqual(self.checks(s["s"]), [])

    def test_the_backlight_comes_on_only_for_a_pop_up_that_shows(self):
        s = self.play(self.cam(), {"snap": "call"}, self.cam(), {"frame": "hold"}, self.door(), {"snap": "queued"},
                      {"frame": "hangup"}, {"answer": []}, {"snap": "door"}, {"call": "close"},
                      self.timer(wake=False), {"snap": "nowake"})
        self.assertEqual(s["call"]["lights"], 1)
        self.assertEqual(s["queued"]["lights"], 1)  # not for another ring, nor for the waiting one
        self.assertEqual(s["door"]["lights"], 2)
        self.assertEqual(s["nowake"]["title"], "Pasta")
        self.assertEqual((s["nowake"]["lights"], s["nowake"]["wakes"]), (2, s["door"]["wakes"]))
