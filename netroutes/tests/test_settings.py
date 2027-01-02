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
        self.assertEqual(self.client.post(self.url, {"route": fx.ROUTE, "action": "stop"}).status_code, 302)
        self.assertTrue(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)
        self.assertEqual(self.fake.opened, 0)

    def test_the_page_lists_the_tvs_clients_and_routes(self):
        page = self.client.get(self.url).content.decode()
        for text in ("Office TV · 20:15:de:b4:17:ee · 192.168.10.124 · Wired", "Via USA (network)",
                     "TVs via USA · CLIENT 1 · off", "BDL to MI Route · on", "Connected",
                     'data-bdh-confirm="Turn the TV route off'):
            self.assertIn(text, page)

    def test_the_nav_entry_is_only_on_sites_with_routes(self):
        self.assertIn(self.url, self.client.get(reverse("hub_settings_phone")).content.decode())
        with self.settings(HUB_NETWORK_ROUTES={}):
            self.assertNotIn(self.url, self.client.get(reverse("hub_settings_phone")).content.decode())


class KeyTests(PageBase):
    def test_the_key_is_never_shown_logged_or_journalled(self):
        with self.assertLogs("netroutes", level=logging.DEBUG) as logs:
            logging.getLogger("netroutes").debug("start")
            resp = self.post(action="key", key="uk-NEW-secret-value-123")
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
        self.post(action="key", key="uk-NEW-secret-value-123")
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before + 1)
        self.post(action="clear_key")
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
            self.assertEqual(self.post(action="pin", fingerprint="CD:" * 31 + "CD").status_code, 302)
            self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cert_sha256, "cd" * 32)
            resp = self.post(action="pin", fingerprint="ef" * 32)
        self.assertContains(resp, "now presents a different certificate", status_code=400)
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cert_sha256, "cd" * 32)

    def test_the_console_address_comes_only_from_site_toml(self):
        with mock.patch.object(views, "read_fingerprint", return_value=fx.PIN) as read:
            self.post(action="read_cert", console="10.0.0.66")
        read.assert_called_once_with("192.168.10.1")


class RoutePinTests(PageBase):
    def repin(self, route_id, vlan=fx.VLAN_ID):
        return self.post(action="routes", route_id=route_id, vlan_route_id=vlan)

    def test_pins_a_disabled_client_route_on_the_wireguard_client(self):
        RouteConfig.objects.filter(name=fx.ROUTE).update(route_id="", iface_id="", vlan_route_id="")
        self.assertEqual(self.repin(fx.TV_ID).status_code, 302)
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.route_id, cfg.iface_id, cfg.vlan_route_id, cfg.vlan_network_id),
                         (fx.TV_ID, fx.IFACE, fx.VLAN_ID, fx.VLAN_NET))
        self.assertEqual(self.fake.writes(), [])

    def test_refusals(self):
        new = {**fx.TV_ROUTE, "_id": fx.OTHER_ID}
        cases = [
            ("enabled", [fx.VLAN_ROUTE, fx.TV_ROUTE, {**new, "enabled": True}], "Turn that route off in UniFi"),
            ("not wg", [fx.VLAN_ROUTE, fx.TV_ROUTE, {**new, "network_id": "wan2"}], "WireGuard client"),
            ("domains", [fx.VLAN_ROUTE, fx.TV_ROUTE, {**new, "domains": [{"domain": "x.com"}]}],
             "Internet traffic of listed devices only"),
            ("network", [fx.VLAN_ROUTE, fx.TV_ROUTE,
                         {**new, "target_devices": [{"network_id": fx.VLAN_NET, "type": "NETWORK"}]}],
             "Internet traffic of listed devices only"),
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
        self.assertEqual(self.post(action="map", tv="office", mac=fx.OFFICE.upper()).status_code, 302)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).cfg_version, before + 1)

    def test_refused_while_the_tv_is_on(self):
        self.toggle("office", True)
        self.assertContains(self.post(action="map", tv="office", mac=fx.SONOS), "on the route right now",
                            status_code=400)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])

    def test_the_disabled_placeholder_may_be_picked_for_a_tv(self):
        # The route is off, so its placeholder isn't live; picking it for a TV is fine and the first
        # "on" writes exactly the TVs.
        self.assertEqual(self.post(action="map", tv="basement_master", mac=fx.SONOS).status_code, 302)
        self.toggle("office", True)
        self.assertEqual(self.fake.macs(), [fx.OFFICE])

    def test_other_refusals(self):
        self.assertContains(self.post(action="map", tv="master_bedroom", mac=fx.OFFICE), "already picked",
                            status_code=400)
        self.assertContains(self.post(action="map", tv="living_room", mac=fx.LIVING), "be picked here",
                            status_code=400)
        self.assertContains(self.post(action="map", tv="office", mac="nope"), "Pick a client", status_code=400)

    def test_refused_when_the_route_cant_be_read(self):
        self.fake.fail["traffic_routes"] = UnifiError("unifi_unreachable")
        self.assertContains(self.post(action="map", tv="office", mac=fx.SONOS), "reach the console", status_code=400)
        self.assertEqual(RouteTv.objects.get(key="office").macs, [fx.OFFICE])


class StopTests(PageBase):
    def test_stop_disables_only_the_tv_route_and_fences(self):
        self.toggle("office", True)
        self.fake.calls.clear()
        resp = self.post(action="stop")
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
        resp = self.post(action="stop")
        self.assertRedirects(resp, f"{self.url}?route={fx.ROUTE}&saved=stop_unconfirmed",
                             fetch_redirect_response=False)
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.stop_state), (False, "unconfirmed"))
        self.refused(self.set(self.mint("office", False)), "stopped")
        self.fake.route()["enabled"] = False  # turned off in UniFi by hand
        self.post(action="recheck")
        self.assertEqual(RouteConfig.objects.get(name=fx.ROUTE).stop_state, "disabled")

    def test_the_fence_holds_when_the_console_is_down(self):
        self.fake.fail["traffic_routes"] = UnifiError("unifi_unreachable")
        self.post(action="stop")
        cfg = RouteConfig.objects.get(name=fx.ROUTE)
        self.assertEqual((cfg.writes_enabled, cfg.stop_state), (False, "unconfirmed"))

    def test_only_resume_reopens_and_tickets_from_before_are_dead(self):
        payload = self.mint("office", True)
        self.post(action="stop")
        self.post(action="recheck")
        self.post(action="map", tv="office", mac=fx.OFFICE)
        self.assertFalse(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)
        self.post(action="resume")
        self.assertTrue(RouteConfig.objects.get(name=fx.ROUTE).writes_enabled)
        self.refused(self.set(payload), "bad_ticket")
        self.assertEqual(self.toggle("office", True)["result"], "confirmed")
