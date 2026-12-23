"""Pop-ups follow the guest list and the viewer (#469, R2): each open alert's
own audience is checked again on a share change, a sign-out and every sync.

Test ids (T9, T20-T24) are the plan's on issue #469.
"""
import asyncio
import importlib
import json
import shutil
import subprocess
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync
from bdh_sdk.alerts import Alert, dismiss, push
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase, TransactionTestCase

from hub import alerts, guest_access
from hub_settings.models import GuestShares

HEADERS = [(b"origin", b"http://testserver"), (b"host", b"testserver")]


def set_shared(*ids):
    GuestShares.objects.update_or_create(pk=1, defaults={"apps": sorted(ids), "revision": 1})
    guest_access.invalidate()


def alert(app="cams", key="motion:front", **kw):
    return Alert(**{"app": app, "key": key, "title": "Front door", "ttl": 45,
                     "embed_url": f"/apps/{app}/_bare/door/", **kw})


class GuestAlertTests(TransactionTestCase):
    def setUp(self):
        import BlackDiamondHub.asgi as asgi

        self.application = importlib.reload(asgi).application
        self.addCleanup(setattr, alerts, "_loop", None)
        guest_access.invalidate()
        self.addCleanup(guest_access.invalidate)
        # The saved list alone decides (the decision itself: test_guest_access).
        patcher = mock.patch.object(guest_access, "guest_can_use", lambda a: a in guest_access.shared_ids())
        patcher.start()
        self.addCleanup(patcher.stop)
        set_shared("cams")
        self.clients = []

    def signed_in(self, user):
        client = Client()
        client.force_login(user)
        self.clients.append(client)
        cookie = f"{settings.SESSION_COOKIE_NAME}={client.session.session_key}"
        return [*HEADERS, (b"cookie", cookie.encode())]

    def screen(self, headers=HEADERS):
        return WebsocketCommunicator(self.application, "/ws/hub/alerts/", headers=headers)

    async def connect(self, *comms):
        for comm in comms:
            self.assertTrue((await comm.connect())[0])

    async def push(self, a):
        await asyncio.to_thread(push, a)

    async def sync(self, comm, ids):
        await comm.send_json_to({"type": "sync", "ids": ids})
        reply = await comm.receive_json_from(timeout=2)
        # Only a reply to a sync is marked as one (R-6: alerts.js counts it).
        self.assertIs(reply.pop("reply", None), True)
        return reply

    def test_t9_audience(self):
        async def run():
            guest = self.screen()
            await self.connect(guest)
            await self.push(alert(app="hidden"))
            await self.push(alert(app="sentinel", key="s"))    # pass-through, never listed
            await self.push(alert(app="cams", key="c"))
            await self.push(alert(app="cams", key="a", admins_only=True))
            got = [await guest.receive_json_from(timeout=2) for _ in range(2)]
            self.assertTrue(await guest.receive_nothing(timeout=0.3))
            await guest.disconnect()
            return got

        got = async_to_sync(run)()
        self.assertEqual([(m["app"], m["key"], m["guest_ok"]) for m in got],
                         [("sentinel", "s", True), ("cams", "c", False)])

    def test_smarthq_text_pop_ups_reach_guests_but_admins_only_stays_private(self):
        def done(**kw):
            return Alert(app="smarthq", key="done:A1", title="Laundry done", ttl=15,
                         message="The laundry cycle has completed.", **kw)

        async def run():
            guest = self.screen()
            await self.connect(guest)
            await self.push(done(admins_only=True))
            await self.push(done())
            got = await guest.receive_json_from(timeout=2)
            self.assertTrue(await guest.receive_nothing(timeout=0.3))
            await guest.disconnect()
            return got

        self.assertNotIn("smarthq", guest_access.shared_ids())
        got = async_to_sync(run)()
        self.assertEqual((got["app"], got["guest_ok"], got["message"], got["embed_url"], got["admins_only"]),
                         ("smarthq", True, "The laundry cycle has completed.", "", False))

    def test_t9_unshare_clears_open_pop_ups(self):
        async def run():
            guest = self.screen()
            await self.connect(guest)
            await self.push(alert())
            shown = await guest.receive_json_from(timeout=2)
            await database_sync_to_async(set_shared)()
            await asyncio.to_thread(alerts.reaudit_all)
            cleared = await guest.receive_json_from(timeout=2)
            again = await self.sync(guest, [shown["id"]])
            await guest.disconnect()
            return shown, cleared, again

        shown, cleared, again = async_to_sync(run)()
        self.assertEqual(cleared, {"type": "clear", "ids": [shown["id"]]})
        self.assertEqual(again, {"type": "clear", "ids": [shown["id"]]})

    def test_t20_admin_only_alert_cleared_on_sign_out(self):
        headers = self.signed_in(User.objects.create_user("stefan", is_staff=True))

        async def run():
            staff = self.screen(headers)
            await self.connect(staff)
            await self.push(alert(key="a", admins_only=True))
            shown = await staff.receive_json_from(timeout=2)
            self.assertEqual(await self.sync(staff, [shown["id"]]), {"type": "clear", "ids": []})
            # Signing out anywhere with this session reaches its screens at once.
            await database_sync_to_async(self.clients[-1].logout)()
            cleared = await staff.receive_json_from(timeout=2)
            again = await self.sync(staff, [shown["id"]])
            await staff.disconnect()
            return shown, cleared, again

        shown, cleared, again = async_to_sync(run)()
        self.assertEqual(cleared, {"type": "clear", "ids": [shown["id"]]})
        self.assertEqual(again, {"type": "clear", "ids": [shown["id"]]})

    def test_t20_demotion_seen_by_the_next_sync(self):
        staff_user = User.objects.create_user("stefan", is_staff=True)
        headers = self.signed_in(staff_user)

        async def run():
            staff = self.screen(headers)
            await self.connect(staff)
            await self.push(alert(app="hidden", key="h"))
            shown = await staff.receive_json_from(timeout=2)
            await database_sync_to_async(User.objects.filter(pk=staff_user.pk).update)(is_staff=False)
            reply = await self.sync(staff, [shown["id"]])
            await staff.disconnect()
            return shown, reply

        shown, reply = async_to_sync(run)()
        self.assertEqual(reply, {"type": "clear", "ids": [shown["id"]]})

    def test_t21_pass_through_survives(self):
        async def run():
            guest = self.screen()
            await self.connect(guest)
            await self.push(alert(app="sentinel", key="s"))
            shown = await guest.receive_json_from(timeout=2)
            await database_sync_to_async(set_shared)()
            await asyncio.to_thread(alerts.reaudit_all)
            quiet = await guest.receive_nothing(timeout=0.3)
            reply = await self.sync(guest, [shown["id"]])
            await guest.disconnect()
            return quiet, reply

        quiet, reply = async_to_sync(run)()
        self.assertTrue(quiet)
        self.assertEqual(reply, {"type": "clear", "ids": []})

    def test_t22_reconnect_clears_what_the_old_socket_showed(self):
        async def run():
            first = self.screen()
            await self.connect(first)
            await self.push(alert())
            shown = await first.receive_json_from(timeout=2)
            await first.disconnect()
            second = self.screen()
            await self.connect(second)
            reply = await self.sync(second, [shown["id"]])
            await second.disconnect()
            return shown, reply

        shown, reply = async_to_sync(run)()
        self.assertEqual(reply, {"type": "clear", "ids": [shown["id"]]})

    def test_t23_no_dismiss_for_an_alert_never_sent(self):
        async def run():
            guest = self.screen()
            await self.connect(guest)
            await self.push(alert(app="hidden", key="h"))
            await asyncio.to_thread(dismiss, "hidden", "h")
            quiet = await guest.receive_nothing(timeout=0.4)
            await guest.disconnect()
            return quiet

        self.assertTrue(async_to_sync(run)())

    def test_t24_unknown_or_forged_ids_reveal_nothing(self):
        async def run():
            guest = self.screen()
            await self.connect(guest)
            await self.push(alert(app="hidden", key="h", admins_only=True))
            live = next(iter(alerts._registry))
            reply = await self.sync(guest, ["f" * 32, live, "x" * 65, 3, None])
            junk = await self.sync(guest, "not a list")
            await guest.disconnect()
            return live, reply, junk

        live, reply, junk = async_to_sync(run)()
        # A live id this socket wasn't sent answers exactly like a made-up one.
        self.assertEqual(reply, {"type": "clear", "ids": ["f" * 32, live]})
        self.assertEqual(junk, {"type": "clear", "ids": []})

    def test_r6_queued_open_rechecked(self):
        """An assistant "open" queued for a screen is checked again when it is
        delivered, like "show": hidden in between, or the viewer signed out,
        and nothing reaches the page."""
        headers = self.signed_in(User.objects.create_user("stefan", is_staff=True))
        layer = alerts.get_channel_layer()

        def opening(app):
            return {"type": "hub.assist", "action": "open", "app": app, "ticket": "t" * 20,
                    "sid": "s1", "title": "Cams", "ttl": 30}

        async def run():
            guest, staff = self.screen(), self.screen(headers)
            await self.connect(guest, staff)
            await layer.group_send(alerts.GROUP, opening("cams"))
            shared = [await guest.receive_json_from(timeout=2), await staff.receive_json_from(timeout=2)]
            await database_sync_to_async(set_shared)()
            await layer.group_send(alerts.GROUP, opening("cams"))
            staff_hidden = await staff.receive_json_from(timeout=2)
            guest_quiet = await guest.receive_nothing(timeout=0.4)
            await database_sync_to_async(self.clients[-1].logout)()
            await staff.receive_nothing(timeout=0.3)      # the sign-out re-audit (nothing open)
            await layer.group_send(alerts.GROUP, opening("cams"))
            staff_quiet = await staff.receive_nothing(timeout=0.4)
            await guest.disconnect()
            await staff.disconnect()
            return shared, staff_hidden, guest_quiet, staff_quiet

        shared, staff_hidden, guest_quiet, staff_quiet = async_to_sync(run)()
        self.assertEqual([m["action"] for m in shared], ["open", "open"])
        self.assertEqual(staff_hidden["action"], "open")   # an admin still may
        self.assertTrue(guest_quiet)
        self.assertTrue(staff_quiet)

    def test_r5_revoked_viewer_gets_no_delivery(self):
        """Round 3, reviewer 5: a delivery renews a pop-up's deadline, so a
        viewer who lost access must get none, neither the alert updated under
        the same key nor a new one, or the page would keep it open past 60 s.
        Two ways to lose it: the app is hidden (guest), or the admin signs
        out (admins_only)."""
        headers = self.signed_in(User.objects.create_user("stefan", is_staff=True))

        async def run():
            guest, staff = self.screen(), self.screen(headers)
            await self.connect(guest, staff)
            await self.push(alert(key="c"))
            shown_guest = await guest.receive_json_from(timeout=2)
            await staff.receive_json_from(timeout=2)
            await self.push(alert(key="a", admins_only=True))
            shown_staff = await staff.receive_json_from(timeout=2)
            # Hidden from guests: the guest's pop-up is cleared ...
            await database_sync_to_async(set_shared)()
            await asyncio.to_thread(alerts.reaudit_all)
            cleared_guest = await guest.receive_json_from(timeout=2)
            await staff.receive_nothing(timeout=0.3)
            # ... and the same alert updated, or a new one, reaches only the admin.
            await self.push(alert(key="c", title="Front door, still there"))
            await self.push(alert(key="c2"))
            staff_got = [await staff.receive_json_from(timeout=2) for _ in range(2)]
            guest_quiet = await guest.receive_nothing(timeout=0.4)
            # Signed out: the admin-only pop-up is cleared, and its update isn't delivered.
            await database_sync_to_async(self.clients[-1].logout)()
            cleared_staff = await staff.receive_json_from(timeout=2)
            await self.push(alert(key="a", admins_only=True, title="Front door, again"))
            staff_quiet = await staff.receive_nothing(timeout=0.4)
            guest_quiet_too = await guest.receive_nothing(timeout=0.1)
            await guest.disconnect()
            await staff.disconnect()
            return (shown_guest, cleared_guest, staff_got, guest_quiet, shown_staff, cleared_staff,
                    staff_quiet, guest_quiet_too)

        (shown_guest, cleared_guest, staff_got, guest_quiet, shown_staff, cleared_staff,
         staff_quiet, guest_quiet_too) = async_to_sync(run)()
        self.assertEqual(cleared_guest, {"type": "clear", "ids": [shown_guest["id"]]})
        self.assertEqual([m["type"] for m in staff_got], ["alert", "alert"])
        self.assertTrue(guest_quiet, "a hidden app's update or new alert renewed the guest's deadline")
        self.assertIn(shown_staff["id"], cleared_staff["ids"])
        self.assertTrue(staff_quiet, "an admin-only update reached a signed-out screen")
        self.assertTrue(guest_quiet_too)


class DeadlineJsTests(SimpleTestCase):
    """T22 (client): with no sync reply, a restricted pop-up closes after 60 s
    and any pop-up after 90 s; a reply resets the clock; a clear closes it."""

    def setUp(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")

    def run_steps(self, steps):
        here = Path(__file__).resolve()
        out = subprocess.run(["node", str(here.with_name("alerts_deadline_harness.js")),
                              str(here.parents[1] / "static" / "hub" / "alerts.js")],
                             input=json.dumps(steps), capture_output=True, text=True, timeout=30, check=True)
        return json.loads(out.stdout)

    def popup(self, guest_ok):
        return {"msg": {"type": "alert", "app": "cams", "key": "k", "title": "t", "ttl": 600,
                        "embed_url": "/apps/cams/_bare/door/", "id": "a" * 32, "guest_ok": guest_ok}}

    def test_restricted_closes_after_60_s(self):
        got = self.run_steps([self.popup(False), {"at": 55000, "open": True}, {"at": 66000, "open": True}])
        self.assertEqual(got["open"], [True, False])
        self.assertIn({"type": "sync", "ids": ["a" * 32]}, got["sent"])

    def test_ux2_the_close_is_silent(self):
        # UX condition 2: losing the connection closes the pop-up with no
        # toast, chime or speech; the open itself may chime.
        got = self.run_steps([self.popup(False), {"at": 1000, "open": True}, {"at": 66000, "open": True},
                              {"at": 120000, "open": True}])
        self.assertEqual(got["open"], [True, False, False])
        self.assertEqual(got["heard"][0], got["heard"][1])
        self.assertEqual(got["heard"][1], got["heard"][2])

    def test_guest_ok_closes_after_90_s(self):
        got = self.run_steps([self.popup(True), {"at": 85000, "open": True}, {"at": 96000, "open": True}])
        self.assertEqual(got["open"], [True, False])

    def test_reply_resets_and_clear_closes(self):
        got = self.run_steps([
            self.popup(False), {"at": 50000}, {"msg": {"type": "clear", "ids": [], "reply": True}},
            {"at": 100000, "open": True},
            {"msg": {"type": "clear", "ids": ["a" * 32]}}, {"open": True},
        ])
        self.assertEqual(got["open"], [True, False])

    def test_r6_pushed_clear_does_not_extend_deadline(self):
        # A clear the hub pushes on its own (a re-audit naming other ids) is
        # not a sync reply: the 60 s still counts from the last real one.
        got = self.run_steps([
            self.popup(False), {"at": 50000}, {"msg": {"type": "clear", "ids": ["b" * 32]}},
            {"at": 59000, "open": True}, {"at": 60500, "open": True},
        ])
        self.assertEqual(got["open"], [True, False])

    def test_r6_silent_socket_closes_at_60s(self):
        # The socket stays open and the page keeps asking, but nothing answers:
        # closed at 60 s (restricted) / 90 s (pass-through), to the timer, not
        # up to a poll interval later.
        got = self.run_steps([self.popup(False), {"at": 59900, "open": True}, {"at": 60100, "open": True}])
        self.assertEqual(got["open"], [True, False])
        self.assertGreaterEqual(sum(1 for m in got["sent"] if m["type"] == "sync"), 3)
        got = self.run_steps([self.popup(True), {"at": 89900, "open": True}, {"at": 90100, "open": True}])
        self.assertEqual(got["open"], [True, False])

    def test_r6_deadline_counts_from_the_latest_delivery(self):
        # Lost replies since long before: a fresh delivery was checked by the
        # hub just now, so it gets its own full 60 s (and not more).
        got = self.run_steps([
            {"at": 200000}, self.popup(False), {"at": 259000, "open": True}, {"at": 260500, "open": True},
        ])
        self.assertEqual(got["open"], [True, False])

    def test_r5_without_further_deliveries_the_deadline_runs_out(self):
        # The client half of reviewer 5: a delivery renews the deadline, but
        # only a delivery; once the hub stops delivering (the viewer lost
        # access) it closes 60 s after the last one.
        got = self.run_steps([
            self.popup(False), {"at": 30000}, self.popup(False),
            {"at": 89000, "open": True}, {"at": 90500, "open": True},
        ])
        self.assertEqual(got["open"], [True, False])


class ConsumerNamesTests(SimpleTestCase):
    """A consumer method must not reuse a name Channels keeps on its base
    classes. A method called `_sync` once made Channels wrap `send` in
    async_to_sync, and every alert socket failed to open."""

    def test_no_consumer_shadows_a_channels_attribute(self):
        import inspect

        from channels.generic.websocket import AsyncJsonWebsocketConsumer

        from hub import remote

        base = set()
        for cls in inspect.getmro(AsyncJsonWebsocketConsumer):
            base |= set(vars(cls))
        for consumer in (alerts.AlertConsumer, remote.RemoteConsumer):
            own = set(vars(consumer))
            allowed = {"connect", "disconnect", "receive_json", "decode_json", "encode_json",
                       "__module__", "__qualname__", "__doc__", "__firstlineno__", "__static_attributes__"}
            self.assertEqual(sorted((own & base) - allowed), [], consumer.__name__)
            self.assertIs(consumer._sync, False)
