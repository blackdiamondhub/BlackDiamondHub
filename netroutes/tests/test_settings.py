"""Settings -> Network routes (code-review checks 2, 4, 5): staff only, pinning, mapping, stop and resume,
and the key never shown."""
import logging
from unittest import mock

from django.contrib.auth import get_user_model
from django.urls import reverse

from hub_settings import vault
from netroutes import core, views
from netroutes.models import RouteConfig, RouteOp, RouteTv
from netroutes.unifi import UnifiError

from . import fixtures as fx
from .base import Base


class PageBase(Base):
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user("boss", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        self.url = reverse("netroutes_settings")

    def post(self, **data):
        return self.client.post(self.url, {"route": fx.ROUTE, **data})


class AccessTests(PageBase):
    def test_staff_only(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.client.post(self.url, {"route": fx.ROUTE, "step": "stop"}).status_code, 302)
        self.assertTrue(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)
        self.assertEqual(self.fake.opened, 0)

    def test_the_page_lists_the_tvs_clients_and_routes(self):
        page = self.client.get(self.url).content.decode()
        for text in ("Office TV · 20:15:de:b4:17:ee</option>", "Via USA (network)",
                     "TVs via USA · 1 device · off", "BDL to MI Route · on", "Connected",
                     "<h2>Network routes</h2>", "Turn all TVs off and stop",
                     'data-bdh-confirm="Turn every TV'):
            self.assertIn(text, page)
        # The picker offers only TVs UniFi fingerprints as Smart TVs, off the VPN network: no plug on the
        # TV's switch, no speaker (the placeholder) and no network TV.
        for text in ("Office TV Outlet", "Sonos Era 300", "Living Room TV ·", "Games Room TV ·", "Always via USA"):
            self.assertNotIn(text, page)

    def test_settings_posts_need_the_csrf_token(self):
        from django.test import Client

        page = Client(enforce_csrf_checks=True)
        page.force_login(self.staff)
        for step in ("stop", "key", "map", "routes", "clear_key"):
            with self.subTest(step=step):
                resp = page.post(self.url, {"route": fx.ROUTE, "step": step, "key": "uk-X", "tv": "office",
                                            "mac": fx.MASTER, "route_id": fx.OTHER_ID})
                self.assertEqual(resp.status_code, 403)
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.route_id), (True, fx.TV_ID))
        self.assertEqual(vault.get_secret(core.VAULT_OWNER, core.KEY_NAME), fx.KEY)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])
        self.assertEqual(self.fake.opened, 0)
        # With the page's own token it goes through.
        token = page.get(self.url).context["csrf_token"]
        resp = page.post(self.url, {"route": fx.ROUTE, "step": "stop", "csrfmiddlewaretoken": str(token)})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)

    def test_the_nav_entry_is_only_on_sites_with_routes(self):
        self.assertIn(self.url, self.client.get(reverse("hub_settings_phone")).content.decode())
        with self.settings(HUB_NETWORK_ROUTES={}):
            self.assertNotIn(self.url, self.client.get(reverse("hub_settings_phone")).content.decode())


class KeyTests(PageBase):
    def test_a_busy_lock_changes_neither_the_key_nor_the_config(self):
        before = RouteConfig.objects.get(name=fx.ROUTE).cfg_version
        with mock.patch.object(core, "site_lock", side_effect=core.Refusal("busy")):
            self.assertContains(self.post(step="key", key="uk-NEW-secret-value-123"), "in progress", status_code=400)
            self.assertContains(self.post(step="clear_key"), "in progress", status_code=400)
        self.assertEqual(vault.get_secret(core.VAULT_OWNER, core.KEY_NAME), fx.KEY)
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before)

    def test_a_failed_vault_write_rolls_the_bump_back(self):
        before = RouteConfig.objects.get(name=fx.ROUTE).cfg_version
        with mock.patch.object(core, "_key_changed", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                core.set_key("uk-NEW-secret-value-123", self.staff)
        self.assertEqual(vault.get_secret(core.VAULT_OWNER, core.KEY_NAME), fx.KEY)  # rolled back together
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before)

    def test_the_key_is_never_shown_logged_or_journalled(self):
        with self.assertLogs("netroutes", level=logging.DEBUG) as logs:
            logging.getLogger("netroutes").debug("start")
            resp = self.post(step="key", key="uk-NEW-secret-value-123")
            self.assertEqual(resp.status_code, 302)
            page = self.client.get(self.url).content.decode()
        self.assertEqual(vault.get_secret(core.VAULT_OWNER, core.KEY_NAME), "uk-NEW-secret-value-123")
        self.assertNotIn("uk-NEW-secret-value-123", page)
        self.assertNotIn(fx.KEY, page)
        self.assertNotIn("uk-NEW", "\n".join(logs.output))
        self.assertNotIn("uk-NEW", repr(list(RouteOp.objects.values())))
        self.assertIn("saved", page)

    def test_a_new_key_invalidates_open_tickets(self):
        before = RouteConfig.objects.get(name=fx.ROUTE).cfg_version
        self.post(step="key", key="uk-NEW-secret-value-123")
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before + 1)
        self.post(step="clear_key")
        self.assertNotIn(core.KEY_NAME, vault.names(core.VAULT_OWNER))

    def test_an_app_cant_read_the_key(self):
        # The hub's own vault owner: the broker's secrets op serves an app only its own secrets.
        from broker.tests.base import auth

        resp = self.client.post("/_broker/rpc/secrets.get", '{"name": "%s"}' % core.KEY_NAME,
                                content_type="application/json", SERVER_PORT="8099",
                                HTTP_AUTHORIZATION=auth(self.app))
        self.assertNotIn(fx.KEY, resp.content.decode())


class PinTests(PageBase):
    def test_trust_rereads_the_certificate_and_must_match(self):
        with mock.patch.object(views, "read_fingerprint", return_value="cd" * 32):
            self.assertEqual(self.post(step="pin", fingerprint="CD:" * 31 + "CD").status_code, 302)
            self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cert_sha256, "cd" * 32)
            resp = self.post(step="pin", fingerprint="ef" * 32)
        self.assertContains(resp, "now presents a different certificate", status_code=400)
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cert_sha256, "cd" * 32)

    def test_the_console_address_comes_only_from_site_toml(self):
        with mock.patch.object(views, "read_fingerprint", return_value=fx.PIN) as read:
            self.post(step="read_cert", console="10.0.0.66")
        read.assert_called_once_with("192.168.10.1")


class RoutePinTests(PageBase):
    def repin(self, route_id, vlan=fx.VLAN_ID):
        return self.post(step="routes", route_id=route_id, vlan_route_id=vlan)

    def test_pins_a_disabled_client_route_on_the_wireguard_client(self):
        RouteConfig.objects.filter(name=fx.ROUTE).update(route_id="", iface_id="", vlan_route_id="",
                                                         placeholder_mac="")
        self.assertEqual(self.repin(fx.TV_ID).status_code, 302)
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.route_id, cfg.iface_id, cfg.vlan_route_id, cfg.vlan_network_id, cfg.placeholder_mac),
                         (fx.TV_ID, fx.IFACE, fx.VLAN_ID, fx.VLAN_NET, fx.SONOS))
        self.assertEqual(self.fake.writes(), [])

    def test_a_route_out_another_wireguard_client_or_with_two_stand_ins_is_refused(self):
        other_wg = "11111111-2222-3333-4444-555555555555"
        self.fake.conns.append({"network_id": other_wg, "type": "wireguard-client", "status": "CONNECTED"})
        new = {**fx.TV_ROUTE, "_id": fx.OTHER_ID}
        cases = [
            ("other tunnel", {**new, "network_id": other_wg}, "WireGuard client to Mercer Island"),
            ("two stand-ins", {**new, "target_devices": [{"client_mac": fx.SONOS, "type": "CLIENT"},
                                                         {"client_mac": fx.OUTLET, "type": "CLIENT"}]},
             "more than one device"),
            ("kill switch", {**new, "kill_switch_enabled": True}, "listed devices only"),
            ("next hop", {**new, "next_hop": "192.168.11.1"}, "listed devices only"),
            ("extra key", {**new, "fallback": "wan"}, "listed devices only"),
        ]
        for name, route, text in cases:
            with self.subTest(name):
                self.fake.routes = [fx.VLAN_ROUTE, fx.TV_ROUTE, route]
                self.assertContains(self.repin(fx.OTHER_ID), text, status_code=400)
                self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).route_id, fx.TV_ID)
        self.assertEqual(self.fake.writes(), [])

    def test_refusals(self):
        new = {**fx.TV_ROUTE, "_id": fx.OTHER_ID}
        cases = [
            ("enabled", [fx.VLAN_ROUTE, fx.TV_ROUTE, {**new, "enabled": True}], "Turn that route off in UniFi"),
            ("not wg", [fx.VLAN_ROUTE, fx.TV_ROUTE, {**new, "network_id": "wan2"}], "WireGuard client"),
            ("domains", [fx.VLAN_ROUTE, fx.TV_ROUTE, {**new, "domains": [{"domain": "x.com"}]}],
             "listed devices only"),
            ("network", [fx.VLAN_ROUTE, fx.TV_ROUTE,
                         {**new, "target_devices": [{"network_id": fx.VLAN_NET, "type": "NETWORK"}]}],
             "listed devices only"),
            ("missing", [fx.VLAN_ROUTE, fx.TV_ROUTE], "on the console any more"),
        ]
        for name, routes, text in cases:
            with self.subTest(name):
                self.fake.routes = routes
                self.assertContains(self.repin(fx.OTHER_ID), text, status_code=400)
                self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).route_id, fx.TV_ID)
        self.fake.routes = [fx.VLAN_ROUTE, fx.TV_ROUTE]
        self.assertContains(self.repin(fx.VLAN_ID, vlan=fx.VLAN_ID), "on the console any more", status_code=400)
        self.assertEqual(self.fake.writes(), [])

    def test_a_repin_cant_leave_the_old_route_on(self):
        self.toggle("office", True)
        self.fake.routes.append({**fx.TV_ROUTE, "_id": fx.OTHER_ID})
        self.assertContains(self.repin(fx.OTHER_ID), "still on", status_code=400)
        self.toggle("office", False)
        self.assertEqual(self.repin(fx.OTHER_ID).status_code, 302)
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).route_id, fx.OTHER_ID)

    def test_the_vlan_route_must_be_one_network_out_the_same_tunnel(self):
        self.fake.routes = [{**fx.VLAN_ROUTE, "network_id": "other"}, fx.TV_ROUTE]
        self.fake.conns.append({"network_id": "other", "type": "wireguard-client", "status": "CONNECTED"})
        self.assertContains(self.repin(fx.TV_ID), "same WireGuard client", status_code=400)


class MapTests(PageBase):
    def test_maps_a_client_and_bumps_the_config(self):
        before = RouteConfig.objects.get(name=fx.ROUTE).cfg_version
        RouteTv.objects.filter(key="office").delete()
        self.assertEqual(self.post(step="map", tv="office", mac=fx.OFFICE.upper()).status_code, 302)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before + 1)

    def test_refused_while_the_tv_is_on(self):
        self.toggle("office", True)
        RouteTv.objects.filter(key="basement_master").delete()
        self.assertContains(self.post(step="map", tv="office", mac=fx.BASEMENT), "on the route right now",
                            status_code=400)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])

    def test_the_placeholder_can_never_be_picked_for_a_tv(self):
        # Code-review check 2: the disabled route's stand-in must never become a live target under a TV's name.
        resp = self.post(step="map", tv="basement_master", mac=fx.SONOS)
        self.assertContains(resp, "holds the TV route", status_code=400)
        self.assertEqual(RouteTv.objects.get(key="basement_master").macs, [fx.BASEMENT])
        self.assertEqual(self.fake.writes(), [])

    def test_only_a_tv_unifi_knows_may_be_picked(self):
        RouteTv.objects.filter(key="basement_master").delete()
        for mac in (fx.OUTLET, fx.LIVING, fx.GAMES, "aa:bb:cc:dd:ee:ff"):  # plug, VLAN TVs, not connected
            with self.subTest(mac=mac):
                self.assertContains(self.post(step="map", tv="basement_master", mac=mac),
                                    "as a TV on this network", status_code=400)
        self.assertFalse(RouteTv.objects.filter(key="basement_master").exists())
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(self.post(step="map", tv="basement_master", mac=fx.BASEMENT).status_code, 302)

    def test_resaving_an_offline_tv_touches_nothing(self):
        self.fake.clients_ = [c for c in fx.CLIENTS if c["mac"] != fx.OFFICE]
        before = RouteConfig.objects.get(name=fx.ROUTE).cfg_version
        self.assertEqual(self.post(step="map", tv="office", mac=fx.OFFICE).status_code, 302)
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before)
        self.assertEqual(self.fake.opened, 0)

    def off_listing_office(self):
        self.toggle("office", True)
        self.toggle("office", False)
        self.assertEqual((self.fake.route()["enabled"], self.fake.macs()), (False, [fx.OFFICE]))
        self.fake.puts.clear()
        self.fake.calls.clear()

    def test_unmapping_the_tv_the_off_route_lists_puts_the_placeholder_back(self):
        self.off_listing_office()
        self.assertEqual(self.post(step="map", tv="office", mac="").status_code, 302)
        self.assertEqual((self.fake.route()["enabled"], self.fake.macs()), (False, [fx.SONOS]))
        self.assertFalse(RouteTv.objects.filter(key="office").exists())
        self.assertIsNone(core.route_problem(self.fake.route(), RouteConfig.objects.get(name=fx.ROUTE),
                                             self.conf(), core.mapped_macs(RouteConfig.objects.get(name=fx.ROUTE),
                                                                           self.conf())))

    def test_remapping_the_tv_the_off_route_lists_moves_it_to_the_new_mac(self):
        self.off_listing_office()
        RouteTv.objects.filter(key="basement_master").delete()
        self.assertEqual(self.post(step="map", tv="office", mac=fx.BASEMENT).status_code, 302)
        self.assertEqual((self.fake.route()["enabled"], self.fake.macs()), (False, [fx.BASEMENT]))
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.BASEMENT])

    def test_no_stand_in_left_is_refused_with_what_to_do(self):
        self.off_listing_office()
        RouteConfig.objects.filter(name=fx.ROUTE).update(placeholder_mac="")
        self.assertContains(self.post(step="map", tv="office", mac=""), "Add any one device to it in UniFi",
                            status_code=400)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])
        self.assertEqual(self.fake.writes(), [])

    def test_a_read_back_that_differs_saves_nothing_and_writes_no_more(self):
        self.off_listing_office()
        before = RouteConfig.objects.get(name=fx.ROUTE).cfg_version
        self.fake.fail["put_traffic_route"] = lambda: None  # "accepted", but nothing changed
        self.assertContains(self.post(step="map", tv="office", mac=""), "didn", status_code=400)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before)
        self.assertEqual(len(self.fake.writes()), 1)
        self.fake.fail["put_after"] = UnifiError("unifi_timeout", maybe_sent=True)  # a lost answer: the same
        self.assertContains(self.post(step="map", tv="office", mac=""), "didn", status_code=400)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])

    def test_a_changed_route_isnt_rewritten_by_a_remap(self):
        self.off_listing_office()
        self.fake.route()["target_devices"].append({"client_mac": fx.OUTLET, "type": "CLIENT"})
        self.assertContains(self.post(step="map", tv="office", mac=""), "changed in UniFi", status_code=400)
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])

    def conf(self):
        from netroutes import siteconf

        return siteconf.get(fx.ROUTE)

    def test_other_refusals(self):
        self.assertContains(self.post(step="map", tv="master_bedroom", mac=fx.OFFICE), "already picked",
                            status_code=400)
        self.assertContains(self.post(step="map", tv="living_room", mac=fx.LIVING), "be picked here",
                            status_code=400)
        self.assertContains(self.post(step="map", tv="office", mac="nope"), "Pick a client", status_code=400)

    def test_refused_when_the_route_cant_be_read(self):
        RouteTv.objects.filter(key="basement_master").delete()
        self.fake.fail["traffic_routes"] = UnifiError("unifi_unreachable")
        self.assertContains(self.post(step="map", tv="office", mac=fx.BASEMENT), "reach the console",
                            status_code=400)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])


class StopTests(PageBase):
    def test_stop_disables_only_the_tv_route_and_fences(self):
        self.toggle("office", True)
        self.fake.calls.clear()
        resp = self.post(step="stop")
        self.assertRedirects(resp, f"{self.url}?route={fx.ROUTE}&saved=stop", fetch_redirect_response=False)
        self.assertEqual(self.fake.route()["enabled"], False)
        self.assertEqual(self.fake.route(fx.VLAN_ID), fx.VLAN_ROUTE)
        self.assertEqual({p["_id"] for p in self.fake.puts[-1:]}, {fx.TV_ID})
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.stop_state), (False, "disabled"))
        self.assertContains(self.client.get(self.url), "Allow changes again")

    def test_an_unconfirmed_stop_stays_stopped_and_can_be_checked_again(self):
        self.toggle("office", True)
        self.fake.fail["put_traffic_route"] = UnifiError("unifi_timeout", maybe_sent=True)
        resp = self.post(step="stop")
        self.assertRedirects(resp, f"{self.url}?route={fx.ROUTE}&saved=stop_unconfirmed",
                             fetch_redirect_response=False)
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.stop_state), (False, "unconfirmed"))
        self.refused(self.set(self.mint("office", False)), "stopped")
        self.fake.route()["enabled"] = False  # turned off in UniFi by hand
        self.post(step="recheck")
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).stop_state, "disabled")

    def test_the_fence_holds_when_the_console_is_down(self):
        self.fake.fail["traffic_routes"] = UnifiError("unifi_unreachable")
        self.post(step="stop")
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.stop_state), (False, "unconfirmed"))

    def test_only_resume_reopens_and_tickets_from_before_are_dead(self):
        payload = self.mint("office", True)
        self.post(step="stop")
        self.post(step="recheck")
        self.post(step="map", tv="office", mac=fx.OFFICE)
        self.assertFalse(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)
        self.post(step="resume")
        self.assertTrue(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)
        self.refused(self.set(payload), "bad_ticket")
        self.assertEqual(self.toggle("office", True)["result"], "confirmed")

    # --- CR7: stop across route drift and interruption ----------------------------------------------
    def test_a_repurposed_enabled_route_is_not_written_and_the_stop_stays_unconfirmed(self):
        self.fake.routes = [fx.VLAN_ROUTE, {**fx.TV_ROUTE, "enabled": True, "matching_target": "DOMAIN",
                                            "domains": [{"domain": "netflix.com"}]}]
        resp = self.post(step="stop")
        self.assertRedirects(resp, f"{self.url}?route={fx.ROUTE}&saved=stop_unconfirmed",
                             fetch_redirect_response=False)
        self.assertEqual(self.fake.writes(), [])
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.stop_state), (False, "unconfirmed"))
        op = RouteOp.objects.filter(kind="stop").latest("pk")
        self.assertEqual((op.state, op.outcome), ("unconfirmed", "shape"))
        page = self.client.get(self.url).content.decode()
        self.assertIn("Check again", page)

    def test_a_foreign_client_on_the_enabled_route_is_still_turned_off(self):
        self.fake.routes = [fx.VLAN_ROUTE, {**fx.TV_ROUTE, "enabled": True, "target_devices": [
            {"client_mac": fx.OFFICE, "type": "CLIENT"}, {"client_mac": fx.OUTLET, "type": "CLIENT"}]}]
        self.post(step="stop")
        self.assertEqual(self.fake.route()["enabled"], False)
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).stop_state, "disabled")
        self.assertEqual(self.fake.route(fx.VLAN_ID), fx.VLAN_ROUTE)

    def test_an_interrupted_stop_is_checked_again_not_trusted(self):
        # The hub died after committing the fence: "stopping" shows as not confirmed until a check.
        self.toggle("office", True)
        RouteConfig.objects.filter(name=fx.ROUTE).update(writes_enabled=False, stop_state="stopping", stop_op=999)
        self.assertContains(self.client.get(self.url), "Check again")
        self.post(step="recheck")
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.stop_state, cfg.stop_op), ("unconfirmed", None))  # still on: not confirmed
        self.assertEqual(self.fake.writes(), ["PUT route"])  # a check never writes
        self.fake.route()["enabled"] = False
        self.post(step="recheck")
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).stop_state, "disabled")

    def test_a_stale_stop_doesnt_overwrite_a_newer_check(self):
        self.toggle("office", True)

        def newer_check_ran(body):
            RouteConfig.objects.filter(name=fx.ROUTE).update(stop_op=None, stop_state="unconfirmed")
        self.fake.on_put = newer_check_ran
        core.stop(fx.ROUTE, self.staff)
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.stop_state), (False, "unconfirmed"))
