"""network_routes.set / .status through the broker, and the action-ticket mint (code-review checks 1-3, 5).

Every test that expects a refusal also checks the fake console: how many times the hub opened it and
what it wrote. "0 UniFi calls" means the console was never even opened."""
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.middleware.csrf import CSRF_SESSION_KEY, _get_new_csrf_string
from django.test import Client

from broker import ticket_views
from broker.models import AppInstall, TicketUse
from broker.tests.base import make_install
from netroutes import core, ops
from netroutes.models import RouteConfig, RouteOp, RouteTv
from netroutes.unifi import UnifiError

from . import fixtures as fx
from .base import PERM, Base

ORIGIN = "http://testserver"


class SetTests(Base):
    def test_on_then_off_confirmed_by_read_back(self):
        got = self.toggle("office", True)
        self.assertEqual(got["result"], "confirmed")
        self.assertEqual(self.fake.route()["enabled"], True)
        self.assertEqual(self.fake.macs(), [fx.OFFICE])  # the placeholder is gone
        # The answer is only {route, result, seq}: no status read after the write (the page reads it again).
        self.assertEqual(set(got), {"route", "result", "seq"})
        self.assertEqual(self.fake.calls, ["GET routes", "PUT route", "GET routes"])
        got = self.toggle("office", False)
        self.assertEqual(got["result"], "confirmed")
        self.assertEqual((self.fake.route()["enabled"], self.fake.macs()), (False, [fx.OFFICE]))
        self.assertEqual(self.last_op().state, "confirmed")

    def test_the_write_keeps_every_other_field_of_the_route(self):
        self.toggle("office", True)
        put = self.fake.puts[0]
        self.assertEqual({k: v for k, v in put.items() if k not in ("enabled", "target_devices")},
                         {k: v for k, v in fx.TV_ROUTE.items() if k not in ("enabled", "target_devices")})
        self.assertEqual(put["target_devices"], [{"client_mac": fx.OFFICE, "type": "CLIENT"}])

    def test_two_tvs_both_stay_on(self):
        self.toggle("office", True)
        self.toggle("master_bedroom", True)
        self.assertEqual(self.fake.macs(), sorted([fx.OFFICE, fx.MASTER]))
        self.toggle("office", False)
        self.assertEqual((self.fake.route()["enabled"], self.fake.macs()), (True, [fx.MASTER]))

    def test_already_so_writes_nothing(self):
        got = self.toggle("office", False)
        self.assertEqual(got["result"], "unchanged")
        self.assertEqual(self.fake.writes(), [])

    def test_the_vlan_route_is_never_written(self):
        self.toggle("office", True)
        self.toggle("office", False)
        self.assertEqual({p["_id"] for p in self.fake.puts}, {fx.TV_ID})
        self.assertEqual(self.fake.route(fx.VLAN_ID), fx.VLAN_ROUTE)

    def test_a_read_back_that_differs_is_unconfirmed(self):
        def tamper(body):
            self.fake.fail["put_traffic_route"] = lambda: self.fake._apply(
                {**body, "target_devices": [{"client_mac": fx.MASTER, "type": "CLIENT"}]})
        self.fake.on_put = tamper
        got = self.toggle("office", True)
        self.assertEqual(got["result"], "unconfirmed")
        self.assertEqual(len(self.fake.writes()), 1)
        self.assertEqual((self.last_op().state, self.last_op().outcome), ("unconfirmed", "read_back"))

    def test_a_read_back_that_fails_is_unconfirmed(self):
        real = self.fake.traffic_routes
        calls = []

        def second_fails():
            calls.append(1)
            if len(calls) == 2:
                raise UnifiError("unifi_timeout")
            return real()
        with mock.patch.object(self.fake, "traffic_routes", second_fails):
            got = self.toggle("office", True)
        self.assertEqual(got["result"], "unconfirmed")

    def test_a_lost_answer_is_unconfirmed_and_never_retried(self):
        for exc in (UnifiError("unifi_timeout", maybe_sent=True), UnifiError("unifi_http_502", maybe_sent=True)):
            with self.subTest(exc=exc.code):
                self.fake.calls.clear()
                self.fake.fail["put_after"] = exc
                seq = self.cfg.__class__.objects.get(name=fx.ROUTE).state_seq
                got = self.toggle("office", not self.fake.route()["enabled"])
                self.assertEqual(got["result"], "unconfirmed")
                self.assertEqual(len(self.fake.writes()), 1)
                self.assertGreater(got["seq"], seq)

    def test_a_write_refused_before_sending_is_an_error_not_a_guess(self):
        self.fake.fail["put_traffic_route"] = UnifiError("unifi_http_400")
        self.refused(self.set(self.mint("office", True)), "unifi_error", 409)
        self.assertEqual(self.last_op().state, "refused")

    def test_a_route_changed_in_unifi_is_left_alone(self):
        cases = {
            "foreign": {"enabled": True, "target_devices": [{"client_mac": fx.SONOS, "type": "CLIENT"}]},
            "repurposed": {"matching_target": "DOMAIN"},
            "other iface": {"network_id": "wan2"},
            "network target": {"target_devices": [{"network_id": fx.VLAN_NET, "type": "NETWORK"}]},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.fake.routes = [fx.VLAN_ROUTE, {**fx.TV_ROUTE, **change}]
                self.fake.calls.clear()
                self.refused(self.set(self.mint("office", True)), "route_invalid", 409)
                self.assertEqual(self.fake.writes(), [])
        self.fake.routes = [fx.VLAN_ROUTE]  # deleted
        self.refused(self.set(self.mint("office", True)), "route_invalid", 409)
        self.fake.routes = [fx.VLAN_ROUTE, {**fx.TV_ROUTE, "_id": fx.OTHER_ID}]  # replaced
        self.refused(self.set(self.mint("office", True)), "route_invalid", 409)
        self.assertEqual(self.fake.writes(), [])

    def test_the_tunnel_being_down_doesnt_block_and_is_reported_apart(self):
        self.fake.conns = [{**fx.VPN_CONNECTIONS[0], "status": "DISCONNECTED"}]
        self.assertEqual(self.toggle("office", True)["result"], "confirmed")
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual((got["tunnel"], got["route_state"]), ("down", "ok"))
        self.assertEqual({t["key"]: t["state"] for t in got["tvs"]}["office"], "on")  # configured, not egress

    def test_seq_grows_with_every_write(self):
        a = self.toggle("office", True)["seq"]
        b = self.toggle("master_bedroom", True)["seq"]
        c = self.toggle("master_bedroom", True)["seq"]  # unchanged
        self.assertLess(a, b)
        self.assertEqual(b, c)


class TicketTests(Base):
    def test_replay_is_refused_and_writes_once(self):
        payload = self.mint("office", True)
        self.ok(self.set(payload))
        self.refused(self.set(payload), "bad_ticket")
        self.assertEqual(len(self.fake.writes()), 1)

    def test_the_ticket_is_for_exactly_one_change(self):
        payload = self.mint("office", True)
        for change in ({"tv": "master_bedroom"}, {"on": False}, {"request_id": "other"}, {"vid": "x" * 20}):
            with self.subTest(change=change):
                self.refused(self.set({**payload, **change}), "bad_ticket")
        self.assertEqual(self.fake.opened, 0)

    def test_another_apps_ticket_is_refused(self):
        other = make_install("other", grants=[PERM], requested=[PERM])
        payload = self.mint("office", True, install=other)
        self.refused(self.set(payload), "bad_ticket")
        self.assertEqual(self.fake.opened, 0)

    def test_a_ticket_minted_before_a_settings_change_is_refused(self):
        for change in (lambda: core.set_key("uk-ROTATED-key", self.admin), lambda: core.clear_key(self.admin)):
            with self.subTest():
                payload = self.mint("office", True)
                change()
                self.refused(self.set(payload), "bad_ticket")
        self.assertEqual(self.fake.opened, 0)

    def test_another_install_with_the_same_grant_is_refused_everywhere(self):
        # site.toml names device_control as the route's app: a second install granted the same permission
        # can't read the status, use its own valid ticket, or mint one.
        other = make_install("other", grants=[PERM], requested=[PERM])
        self.refused(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}, install=other), "forbidden")
        self.refused(self.set(self.mint("office", True, install=other), install=other), "forbidden")
        from broker.ticket_views import Refused

        other.refresh_from_db()
        with self.assertRaises(Refused) as got:
            ops.check_action(other, {"route": fx.ROUTE, "tv": "office", "on": True})
        self.assertEqual(got.exception.code, "not_granted")
        self.assertEqual(self.fake.opened, 0)
        self.assertFalse(RouteOp.objects.filter(kind="set").exists())

    def test_the_spend_and_the_journal_commit_before_unifi(self):
        seen = {}

        def look(*a, **kw):
            seen["ops"] = list(RouteOp.objects.values_list("state", flat=True))
            seen["uses"] = TicketUse.objects.filter(kind="action").count()
        with mock.patch.object(core, "pause_point", look):
            self.toggle("office", True)
        self.assertEqual(seen, {"ops": ["spent"], "uses": 1})

    def test_only_route_tv_and_on_may_be_sent(self):
        # A TV is named by its key: an app can't hand the hub a MAC or a UniFi id.
        for extra in ({"mac": fx.SONOS}, {"client_mac": fx.SONOS}, {"route_id": fx.VLAN_ID}):
            with self.subTest(extra=extra):
                self.refused(self.set({**self.mint("office", True), **extra}), "invalid")
        self.assertEqual(self.fake.opened, 0)

    def test_without_the_grant_nothing_happens(self):
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[])
        self.refused(self.set(self.mint("office", True)), "forbidden")
        self.refused(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}), "forbidden")
        self.assertEqual(self.fake.opened, 0)

    def test_a_grant_for_another_route_doesnt_cover_this_one(self):
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=["unifi.route:other"],
                                                         requested_permissions=["unifi.route:other"])
        self.refused(self.set(self.mint("office", True)), "forbidden")


class ForgedTargetTests(Base):
    """A ticket minted straight from the hub's key (skipping the mint's check) still can't reach a TV that
    isn't a mapped toggle TV: execute() checks again under the lock."""

    def test_network_unmapped_and_unknown_tvs_are_refused_with_no_unifi_call(self):
        RouteTv.objects.filter(key="basement_master").delete()
        for tv in ("living_room", "games_room", "basement_master", "kitchen"):
            with self.subTest(tv=tv):
                self.refused(self.set(self.mint(tv, True)), "config_changed", 409)
        self.assertEqual(self.fake.opened, 0)


class PausedTicketTests(Base):
    """Code-review check 1: whatever changes between the spend and the locked checks stops the toggle
    with 0 UniFi calls."""

    def paused(self, change, code):
        payload = self.mint("office", True)
        with mock.patch.object(core, "pause_point", change):
            self.refused(self.set(payload), code, 409)
        self.assertEqual(self.last_op().state, "refused")
        self.assertEqual(self.last_op().outcome, code)

    def test_revoked_grant(self):
        self.paused(lambda: AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[]),
                    "authority_changed")
        self.assertEqual(self.fake.opened, 0)

    def test_reinstalled_app(self):
        def reinstall():
            AppInstall.objects.filter(pk=self.app.pk).delete()
            make_install("device_control", grants=[PERM], requested=[PERM])
        self.paused(reinstall, "authority_changed")
        self.assertEqual(self.fake.opened, 0)

    def test_rotated_token(self):
        self.paused(lambda: AppInstall.objects.filter(pk=self.app.pk).update(generation=self.app.generation + 1),
                    "authority_changed")
        self.assertEqual(self.fake.opened, 0)

    def test_signed_out(self):
        self.paused(lambda: Session.objects.filter(session_key=self.sk).delete(), "authority_changed")
        self.assertEqual(self.fake.opened, 0)

    def test_demoted(self):
        self.paused(lambda: get_user_model().objects.filter(pk=self.admin.pk).update(is_staff=False),
                    "authority_changed")
        self.assertEqual(self.fake.opened, 0)

    def test_password_changed(self):
        def change():
            self.admin.set_password("new password")
            self.admin.save()
        self.paused(change, "authority_changed")
        self.assertEqual(self.fake.opened, 0)

    def test_settings_changed(self):
        def remap():
            RouteTv.objects.filter(key="office").update(macs=[fx.SONOS])
            RouteConfig.objects.filter(name=fx.ROUTE).update(cfg_version=99)

        for change in (lambda: core.set_key("uk-ROTATED-key", self.admin),
                       lambda: core.save_pin(fx.ROUTE, "cd" * 32, self.admin),
                       remap):
            with self.subTest():
                self.paused(change, "config_changed")
        self.paused(lambda: core.clear_key(self.admin), "not_configured")  # key removed: nothing to send
        self.assertEqual(self.fake.opened, 0)

    def test_tv_unmapped(self):
        def unmap():
            RouteTv.objects.filter(key="office").delete()
        self.paused(unmap, "config_changed")
        self.assertEqual(self.fake.opened, 0)

    def test_stopped(self):
        # A spent ticket queued behind a stop: the stop disables the route (an already-off route needs no
        # write) and the toggle never writes.
        self.paused(lambda: core.stop(fx.ROUTE, self.admin), "stopped")
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(self.fake.route()["enabled"], False)


class WallScreenLeaseTests(Base):
    """CR3-2: an admin signed in on a wall screen by a lease. Losing the lease before the spend leaves the
    ticket unspent (it is refused live, T1); losing it after the spend, before the locked checks, stops the
    toggle (T2). Either way UniFi is never opened."""

    def setUp(self):
        super().setUp()
        from datetime import timedelta

        from django.utils import timezone
        from wallscreens.core import SESSION_DEVICE
        from wallscreens.models import ScreenLease, WallScreen

        self.screen = WallScreen.objects.create(name="Wall screen", secret_hash="x" * 64)
        c = Client()
        c.force_login(self.admin)
        s = c.session
        s[SESSION_DEVICE] = self.screen.public_id
        s.save()
        self.sk = s.session_key
        self.lease = ScreenLease.objects.create(screen=self.screen, session_key=self.sk, principal=self.admin,
                                                actor=self.admin, reason=ScreenLease.MANUAL, since=timezone.now(),
                                                expires=timezone.now() + timedelta(hours=1))
        p = mock.patch("hub.alerts.send_to", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def sign_out(self):
        from wallscreens import core as screens

        self.assertTrue(screens.sign_out(self.screen, actor=self.admin))

    def test_with_the_lease_the_toggle_works(self):
        self.assertEqual(self.toggle("office", True)["result"], "confirmed")

    def test_a_lease_lost_before_the_spend_leaves_the_ticket_unspent(self):
        payload = self.mint("office", True)
        self.sign_out()
        self.refused(self.set(payload), "authority_changed", 409)
        self.assertFalse(TicketUse.objects.exists())
        self.assertFalse(RouteOp.objects.filter(kind="set").exists())
        self.assertEqual(self.fake.opened, 0)

    def test_an_expired_lease_is_refused_the_same_way(self):
        from datetime import timedelta

        from django.utils import timezone

        payload = self.mint("office", True)
        type(self.lease).objects.filter(pk=self.lease.pk).update(expires=timezone.now() - timedelta(seconds=1))
        self.refused(self.set(payload), "authority_changed", 409)
        self.assertFalse(TicketUse.objects.exists())
        self.assertEqual(self.fake.opened, 0)

    def test_a_lease_lost_after_the_spend_stops_the_toggle(self):
        payload = self.mint("office", True)
        with mock.patch.object(core, "pause_point", self.sign_out):
            self.refused(self.set(payload), "authority_changed", 409)
        self.assertEqual((self.last_op().state, self.last_op().outcome), ("refused", "authority_changed"))
        self.assertTrue(TicketUse.objects.exists())  # spent: a replay can't try again
        self.assertEqual(self.fake.opened, 0)


class StatusTests(Base):
    def test_status_names_tvs_and_states_but_no_macs_or_ids(self):
        self.toggle("office", True)
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual(got["route_state"], "ok")
        self.assertEqual(got["tunnel"], "connected")
        self.assertEqual([(t["key"], t["mode"], t["state"]) for t in got["tvs"]], [
            ("office", "toggle", "on"), ("master_bedroom", "toggle", "off"), ("basement_master", "toggle", "off"),
            ("living_room", "network", "on"), ("games_room", "network", "on")])
        text = json.dumps(got)
        for secret in (fx.OFFICE, fx.TV_ID, fx.VLAN_ID, fx.IFACE, "192.168.", fx.KEY):
            self.assertNotIn(secret, text)

    def test_network_tvs_arent_usa_when_the_vlan_route_is_off(self):
        self.fake.route(fx.VLAN_ID)["enabled"] = False
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual({t["key"]: t["state"] for t in got["tvs"]}["living_room"], "unknown")

    def test_network_tvs_arent_usa_when_the_vlan_route_changed_shape(self):
        for change in ({"network_id": "11111111-2222-3333-4444-555555555555"}, {"next_hop": "10.0.0.1"},
                       {"target_devices": [{"network_id": "ffffffff-2222-3333-4444-555555555555",
                                            "type": "NETWORK"}]}):
            with self.subTest(change=change):
                self.fake.routes = [{**fx.VLAN_ROUTE, **change}, fx.TV_ROUTE]
                got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
                self.assertEqual({t["key"]: t["state"] for t in got["tvs"] if t["mode"] == "network"},
                                 {"living_room": "unknown", "games_room": "unknown"})

    def test_an_interrupted_stop_reads_as_stopping_while_the_route_is_still_on(self):
        self.toggle("office", True)
        RouteConfig.objects.filter(name=fx.ROUTE).update(writes_enabled=False, stop_state="stopping", stop_op=1)
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual((got["route_state"], got["stop_state"]), ("stopped", "stopping"))

    def test_the_stop_state_comes_from_the_fresh_read_not_the_record(self):
        """Round 3 item 4: a recorded "disabled" must not survive a fresh read showing the route on (someone
        turned it on in UniFi, or a stale write landed); and a fresh read showing it off is "disabled"
        whatever the record says."""
        self.toggle("office", True)
        RouteConfig.objects.filter(name=fx.ROUTE).update(writes_enabled=False, stop_state="disabled", stop_op=5)
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual((got["route_state"], got["stop_state"]), ("stopped", "unconfirmed"))
        self.fake.route()["enabled"] = False
        RouteConfig.objects.filter(name=fx.ROUTE).update(stop_state="unconfirmed")
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual(got["stop_state"], "disabled")
        self.fake.routes = [fx.VLAN_ROUTE]  # the route deleted in UniFi: off too
        self.assertEqual(self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))["stop_state"], "disabled")

    def test_a_stalled_health_read_keeps_the_tv_states(self):
        """Round 3 item 5: routes answer, /vpn/connections stalls. The health read is cut at its own bound;
        the TV states are still reported (tunnel unknown), well inside the page's 8 s."""
        import time

        self.toggle("office", True)

        def stall():
            # What Console does when its deadline passes mid-read: stop waiting and give up.
            left = self.fake.deadline - time.monotonic()
            time.sleep(max(0.0, left))
            raise UnifiError("unifi_timeout")
        self.fake.fail["vpn_connections"] = stall
        began = time.monotonic()
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        took = time.monotonic() - began
        self.assertEqual(got["tunnel"], "unknown")
        self.assertEqual(got["route_state"], "ok")
        self.assertEqual({t["key"]: t["state"] for t in got["tvs"] if t["mode"] == "toggle"},
                         {"office": "on", "master_bedroom": "off", "basement_master": "off"})
        self.assertLess(took, core.STATUS_HEALTH_S + 1.0)
        self.assertLess(core.STATUS_ROUTES_S + core.STATUS_HEALTH_S, 8.0 - 1.0)

    def test_a_stalled_route_read_is_cut_at_its_own_bound(self):
        """Round 4 item 4: /trafficroutes stalls. The status op must give the route read its own 4.5 s
        deadline (``STATUS_ROUTES_S``) and answer ``unreachable`` inside the page's 8 s. Without that
        deadline the read has none at all: the fake then waits like a silent console on its socket
        timeouts (capped at 9 s here), and both the deadline and the timing asserts fail."""
        import time

        self.toggle("office", True)
        seen = []

        def stall():
            seen.append(None if self.fake.deadline is None else self.fake.deadline - time.monotonic())
            wait = 9.0 if self.fake.deadline is None else max(0.0, self.fake.deadline - time.monotonic())
            time.sleep(wait)
            raise UnifiError("unifi_timeout")
        self.fake.fail["traffic_routes"] = stall
        began = time.monotonic()
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        took = time.monotonic() - began
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0], "the route read ran with no deadline")
        self.assertAlmostEqual(seen[0], core.STATUS_ROUTES_S, delta=0.5)
        self.assertEqual((got["route_state"], got["error"]), ("unreachable", "unifi_timeout"))
        self.assertEqual({t["state"] for t in got["tvs"]}, {"unknown"})
        self.assertGreater(took, core.STATUS_ROUTES_S - 0.5)
        self.assertLess(took, core.STATUS_ROUTES_S + 1.0)
        self.assertLess(took, 8.0 - 1.0)

    def test_an_unreachable_console_is_its_own_state(self):
        self.fake.fail["traffic_routes"] = UnifiError("unifi_unreachable")
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual((got["route_state"], got["error"]), ("unreachable", "unifi_unreachable"))
        self.assertEqual({t["state"] for t in got["tvs"]}, {"unknown"})

    def test_an_invalid_route_shows_no_tv_as_on(self):
        self.fake.routes = [fx.VLAN_ROUTE, {**fx.TV_ROUTE, "enabled": True}]  # lists the placeholder: foreign
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual((got["route_state"], got["problem"]), ("invalid", "foreign"))
        self.assertEqual({t["state"] for t in got["tvs"] if t["mode"] == "toggle"}, {"unknown"})

    def test_not_configured_without_a_key(self):
        from hub_settings import vault

        vault.delete_secret(core.VAULT_OWNER, core.KEY_NAME)
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual((got["configured"], got["route_state"]), (False, "not_configured"))
        self.assertEqual(self.fake.opened, 0)
        self.refused(self.set(self.mint("office", True)), "not_configured", 409)

    def test_stopped_is_reported_and_refused(self):
        core.stop(fx.ROUTE, self.admin)
        got = self.ok(self.rpc(ops.OP_STATUS, {"route": fx.ROUTE}))
        self.assertEqual((got["route_state"], got["stop_state"]), ("stopped", "disabled"))
        self.refused(self.set(self.mint("office", True)), "stopped", 409)

    def test_an_unknown_route_is_refused(self):
        self.refused(self.rpc(ops.OP_STATUS, {"route": "Bad Name"}), "invalid")
        self.refused(self.rpc(ops.OP_STATUS, {"route": "other"}), "forbidden")


class MintTests(Base):
    """The page asks the hub for an action ticket (``bdh.actionTicket``): admins only, and only for a
    mapped toggle TV of a configured route the app is granted."""

    def setUp(self):
        super().setUp()
        ticket_views.limiter.reset()
        self.addCleanup(ticket_views.limiter.reset)
        self.page = self.page_for(self.admin)

    def page_for(self, user):
        page = Client(enforce_csrf_checks=True)
        if user is not None:
            page.force_login(user)
        session = page.session
        page.csrf = _get_new_csrf_string()  # each page its own token
        session[CSRF_SESSION_KEY] = page.csrf
        session.save()
        if user is None:
            page.cookies["sessionid"] = session.session_key
        return page

    def mint_http(self, args, page=None, rid="r1"):
        page = page or self.page
        return page.post("/_bdh/tickets/action", json.dumps({
            "app_id": "device_control", "op": ops.OP_SET, "args": args, "request_id": rid}),
            content_type="application/json", HTTP_X_CSRFTOKEN=page.csrf, HTTP_ORIGIN=ORIGIN,
            HTTP_SEC_FETCH_SITE="same-origin")

    def test_admin_mints_then_the_app_toggles(self):
        resp = self.mint_http({"route": fx.ROUTE, "tv": "office", "on": True})
        self.assertEqual(resp.status_code, 200, resp.content)
        from broker import visitor

        vid = visitor.vid(self.page.session.session_key)
        got = self.ok(self.set({"route": fx.ROUTE, "tv": "office", "on": True, "ticket": resp.json()["ticket"],
                                "vid": vid, "request_id": "r1"}))
        self.assertEqual(got["result"], "confirmed")
        op = self.last_op()
        self.assertEqual((op.user_id, op.app_id, op.tv, op.on), (self.admin.pk, "device_control", "office", True))

    def test_a_non_admin_is_refused(self):
        staff_less = get_user_model().objects.create_user("guest1")
        for page in (self.page_for(staff_less), self.page_for(None)):
            with self.subTest():
                with mock.patch("hub.guest_access.guest_can_use", return_value=True):
                    resp = self.mint_http({"route": fx.ROUTE, "tv": "office", "on": True}, page=page)
                self.assertEqual(resp.status_code, 403, resp.content)
                self.assertEqual(resp.json()["error"], "not_admitted")
        self.assertEqual(self.fake.opened, 0)

    def test_anything_but_a_mapped_toggle_tv_is_refused(self):
        RouteTv.objects.filter(key="basement_master").delete()
        cases = {
            "living_room": "not_found", "games_room": "not_found", "basement_master": "not_found",
            "kitchen": "not_found",
        }
        for tv, code in cases.items():
            with self.subTest(tv=tv):
                resp = self.mint_http({"route": fx.ROUTE, "tv": tv, "on": True})
                self.assertEqual(resp.json()["error"], code, resp.content)
        for args in ({"route": fx.ROUTE, "tv": "office", "on": True, "mac": fx.SONOS},
                     {"route": fx.ROUTE, "mac": fx.SONOS, "on": True},
                     {"route": fx.ROUTE, "tv": fx.SONOS, "on": True},
                     {"route": fx.ROUTE, "tv": "office", "on": "yes"}):
            with self.subTest(args=args):
                self.assertEqual(self.mint_http(args).json()["error"], "invalid_value")
        self.assertEqual(self.fake.opened, 0)

    def test_not_granted_not_configured_and_stopped(self):
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[])
        self.assertEqual(self.mint_http({"route": fx.ROUTE, "tv": "office", "on": True}).json()["error"],
                         "not_granted")
        AppInstall.objects.filter(pk=self.app.pk).update(granted_permissions=[PERM])
        core.stop(fx.ROUTE, self.admin)
        self.assertEqual(self.mint_http({"route": fx.ROUTE, "tv": "office", "on": True}).json()["error"],
                         "stopped")
        RouteConfig.objects.filter(name=fx.ROUTE).update(cert_sha256="")
        self.assertEqual(self.mint_http({"route": fx.ROUTE, "tv": "office", "on": True}).json()["error"],
                         "not_configured")
