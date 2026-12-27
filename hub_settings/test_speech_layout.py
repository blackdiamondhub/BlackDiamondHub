from unittest import mock

from django.contrib.auth import get_user_model
from django.test import tag
from django.urls import reverse

from tests.selenium_helpers import SeleniumTestCase, login_via_browser, wait_for_paint

from .models import Speaker

# The switch's track, and its knob relative to the track (the ::after, moved by its transform).
GEOMETRY = """
const tog = document.querySelector('.hst-sp-table .hst-tog');
const track = tog.querySelector('span');
const t = track.getBoundingClientRect(), b = tog.getBoundingClientRect();
const k = getComputedStyle(track, '::after');
const shift = new DOMMatrix(k.transform === 'none' ? undefined : k.transform).m41;
const left = parseFloat(k.left) + shift, top = parseFloat(k.top);
return {box: [b.width, b.height], track: [t.width, t.height],
        knob: [left, top, left + parseFloat(k.width), top + parseFloat(k.height)]};
"""


@tag("selenium")
class SpeakerSwitchLayoutTest(SeleniumTestCase):
    """The "Offer for announcements" switches in the speaker table are compact toggles (a table cell
    once stretched them into a long bar with the knob hanging below)."""

    def setUp(self):
        super().setUp()
        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        Speaker.objects.create(native_id="sonos:RINCON_1", kind=Speaker.SONOS, driver="sonos", name="Kitchen")
        Speaker.objects.create(native_id="alexa:ha:media_player.echo", kind=Speaker.ALEXA, driver="alexa",
                               name="Echo", enabled=False)
        patcher = mock.patch("bdh_sdk.speakers.list_speakers", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_switches_are_compact_with_the_knob_inside(self):
        login_via_browser(self.browser, self.live_server_url)
        self.browser.get(self.live_server_url + reverse("hub_settings_speech"))
        wait_for_paint(self.browser)
        for _ in range(2):  # on, then off
            g = self.browser.execute_script(GEOMETRY)
            with self.subTest(geometry=g):
                # The drawn switch is compact; the box around it is the 48 px tap target (UI rule 1).
                width, height = g["track"]
                self.assertLess(width, 80)
                self.assertLess(height, 40)
                self.assertEqual(g["box"][0], width)
                self.assertGreaterEqual(g["box"][1], 48)
                x0, y0, x1, y1 = g["knob"]  # relative to the track
                self.assertTrue(0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height, g)
            self.browser.execute_script(
                "const i = document.querySelector('.hst-sp-table .hst-tog input');"
                "i.checked = !i.checked;")

@tag("selenium")
class ScreenSpeakerPageTest(SeleniumTestCase):
    """Wall screens on Settings → Speech (#597): their rows, the note, the switch and the Test result, at the
    real widths."""

    def setUp(self):
        super().setUp()
        from hub import screen_speakers, screens
        from wallscreens.tests.rig import Wall

        get_user_model().objects.create_user("testuser", password="testpassword", is_staff=True)
        Speaker.objects.create(native_id="sonos:RINCON_1", kind=Speaker.SONOS, driver="sonos", name="Kitchen")
        screens.reset()
        screen_speakers.reset()
        self.addCleanup(screens.reset)
        self.addCleanup(screen_speakers.reset)
        self.great = Wall("Great room")
        screen_speakers.mark("chan.great", self.great.id, "k")
        lobby = Wall("Lobby Screen")
        lobby.check_in()  # its kiosk says 1.18
        lobby.connect()
        # The Test picker gets the same list apps get.
        from .speakers import inventory
        patcher = mock.patch("bdh_sdk.speakers.list_speakers", side_effect=inventory.pairs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self):
        login_via_browser(self.browser, self.live_server_url)
        self.browser.get(self.live_server_url + reverse("hub_settings_speech"))
        wait_for_paint(self.browser)

    def js(self, script, *args):
        return self.browser.execute_script(script, *args)

    def test_rows_note_and_test_result(self):
        from . import speakers as hub_speakers

        self.open()
        rows = self.js("""return [...document.querySelectorAll('.hst-sp-table tbody tr')].map(
            tr => [...tr.querySelectorAll('td')].map(td => td.innerText.trim()));""")
        flat = [" | ".join(r) for r in rows]
        self.assertTrue(any("Great room" in r and "Wall screen" in r and "Plays audio" in r and "Online" in r
                            for r in flat), flat)
        self.assertTrue(any("Lobby Screen" in r and "Needs update" in r for r in flat), flat)
        note = self.js("return document.querySelector('[data-speakers-note]').innerText")
        self.assertIn("Wall screens play it through the screen’s own speaker", note)
        options = self.js("return [...document.querySelectorAll('select[name=speaker] option')].map(o => o.text)")
        self.assertIn("Great room (Wall screen)", options)
        self.assertIn("Lobby Screen - offline", options)

        gid = "display:" + self.great.id
        for status, reason, cls, text in (
                ("played", "", "ok", "Played on Great room (Wall screen)."),
                ("quiet", "quiet", "neutral", "Not played: Great room (Wall screen) stays quiet overnight"),
                ("failed", "timeout", "bad", "Sent, but Great room (Wall screen) didn't confirm it played.")):
            def fake(_self, message, ids, detail=False, reasons=None, **kw):
                if reason:
                    reasons[ids[0]] = reason
                return {ids[0]: status}

            with self.subTest(status), mock.patch.object(hub_speakers.HubSpeakers, "announce", fake):
                self.js("document.querySelector('select[name=speaker]').value = arguments[0]", gid)
                self.js("document.querySelector('[data-speak]').click()")
                self.wait_for(lambda: text in self.js("return document.querySelector('[data-test-card] output')"
                                                      ".textContent"))
                self.assertEqual(self.js("return document.querySelector('[data-test-card] output').className"), cls)

    def wait_for(self, check, timeout=5):
        import time

        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.1)
        self.fail("timed out")

    def test_nothing_overflows_its_card(self):
        self.open()
        for width in (390, 601, 800, 1024, 1280, 1440, 1680, 1920):
            with self.subTest(width=width):
                self.browser.set_window_size(width, 1000)
                over = self.js("""return [...document.querySelectorAll('.hst-card')].filter(
                    c => c.scrollWidth > c.clientWidth + 1).map(c => [(c.querySelector('h3') || {}).textContent,
                    c.clientWidth, c.scrollWidth, [...c.querySelectorAll('*')].filter(
                    e => e.getBoundingClientRect().right > c.getBoundingClientRect().right + 1).map(
                    e => e.tagName + '.' + e.className + ':' + (e.textContent || '').slice(0, 30)).slice(0, 4)]);""")
                self.assertEqual(over, [])
        self.browser.set_window_size(1920, 1080)
