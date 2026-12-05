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
