"""Wall screens come first in every speaker list (#601).

``make_mixed`` makes one list with speakers of every kind whose names sort before, between and after the wall
screens, so a list that sorts by name or label alone fails. The broker ops (``broker.tests.test_screen_speaker_rpc``)
and Settings → Speech (``hub_settings.test_speech``) reuse it; the tests here cover the inventory itself.
"""
from unittest import mock

from django.test import TestCase

from .models import Speaker
from .speakers import inventory
from hub.tests import clocks

# Every test here runs at 23:30 and at 12:00, so one that leans on the time of day fails on every run.
load_tests = clocks.night_and_noon

# Non-screen speakers in their order before #601 (label/name order), which they must keep.
OTHERS = ["sonos:RINCON_ATRIUM", "sonos:RINCON_BASEMENT", "alexa:1:media_player.bedroom", "ha:1:media_player.zed"]


def make_mixed():
    """Add the non-screen speakers; the test adds the wall screens itself."""
    rows = (("sonos:RINCON_ATRIUM", Speaker.SONOS, "Atrium", True),
            ("sonos:RINCON_BASEMENT", Speaker.SONOS, "Basement", False),
            ("alexa:1:media_player.bedroom", Speaker.ALEXA, "Bedroom", True),
            ("ha:1:media_player.zed", Speaker.HA, "Zed", True))
    for native_id, kind, name, online in rows:
        Speaker.objects.create(native_id=native_id, kind=kind, driver=kind, name=name, online=online)
    # Switched off: in no app's list, but still a row in the Settings table (so the admin can switch it on).
    Speaker.objects.create(native_id="sonos:RINCON_OFF", kind=Speaker.SONOS, driver="sonos", name="Aaa",
                           enabled=False)


# The Settings table also lists the switched-off speaker, in name order among the others.
TABLE_OTHERS = ["sonos:RINCON_OFF"] + OTHERS


def assert_screens_first(test, ids, screens, others=OTHERS):
    """``ids`` is ``screens`` (in that order) and then ``others`` (in that order)."""
    test.assertEqual(list(ids), list(screens) + list(others))


class InventoryOrderTests(TestCase):
    def setUp(self):
        from hub import screen_speakers
        from wallscreens.tests.rig import Wall

        screen_speakers.reset()
        self.addCleanup(screen_speakers.reset)
        patcher = mock.patch.object(inventory, "_safe_refresh")
        patcher.start()
        self.addCleanup(patcher.stop)
        make_mixed()
        # Names that sort among the others ("Attic" before "Bedroom", "Great room" between), one online.
        self.attic = "display:" + Wall("Attic").id
        great = Wall("Great room")
        screen_speakers.mark("chan.great", great.id, "k")
        self.great = "display:" + great.id

    def test_pairs_and_devices_list_screens_first(self):
        assert_screens_first(self, [i for i, _label in inventory.pairs()], [self.attic, self.great])
        assert_screens_first(self, [d["id"] for d in inventory.devices()], [self.attic, self.great])

    def test_several_screens_keep_their_order(self):
        from wallscreens.tests.rig import Wall

        aaa = "display:" + Wall("Aardvark").id  # before every other screen by name
        assert_screens_first(self, [i for i, _label in inventory.pairs()], [aaa, self.attic, self.great])
        assert_screens_first(self, [d["id"] for d in inventory.devices()], [aaa, self.attic, self.great])

    def test_without_screens_the_others_keep_their_order(self):
        with mock.patch.object(inventory, "screens_ok", return_value=False):
            assert_screens_first(self, [i for i, _label in inventory.pairs()], [])
            assert_screens_first(self, [d["id"] for d in inventory.devices()], [])
