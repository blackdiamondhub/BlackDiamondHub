"""Route membership and the checks on what UniFi returns (code-review checks 2 and 3), on the recorded
Sun Peaks routes. No database needed for most; the cfg is an unsaved RouteConfig."""
import copy

from django.test import SimpleTestCase

from netroutes import core, siteconf
from netroutes.models import RouteConfig

from . import fixtures as fx


def cfg():
    return RouteConfig(name=fx.ROUTE, route_id=fx.TV_ID, iface_id=fx.IFACE, vlan_route_id=fx.VLAN_ID,
                       vlan_network_id=fx.VLAN_NET, cert_sha256=fx.PIN, placeholder_mac=fx.SONOS)


def tv_route(enabled=False, macs=(fx.SONOS,), **changes):
    r = copy.deepcopy(fx.TV_ROUTE)
    r.update(enabled=enabled, target_devices=[{"client_mac": m, "type": "CLIENT"} for m in macs], **changes)
    return r


MAPPED = {fx.OFFICE, fx.MASTER, fx.BASEMENT}
CONF = siteconf.parse(fx.SITE_TABLES)[fx.ROUTE]


class PlanTests(SimpleTestCase):
    def test_first_on_drops_the_placeholder_so_it_never_becomes_live(self):
        self.assertEqual(core.plan(tv_route(False, [fx.SONOS]), {fx.OFFICE}, True), (True, [fx.OFFICE]))

    def test_a_second_tv_joins_the_live_list(self):
        self.assertEqual(core.plan(tv_route(True, [fx.OFFICE]), {fx.MASTER}, True),
                         (True, sorted([fx.OFFICE, fx.MASTER])))

    def test_off_removes_only_that_tv(self):
        self.assertEqual(core.plan(tv_route(True, [fx.OFFICE, fx.MASTER]), {fx.OFFICE}, False), (True, [fx.MASTER]))

    def test_last_off_disables_and_keeps_a_non_empty_list(self):
        # UniFi refuses an empty target list (400), so the last TV stays listed in a disabled route.
        self.assertEqual(core.plan(tv_route(True, [fx.OFFICE]), {fx.OFFICE}, False), (False, [fx.OFFICE]))

    def test_no_write_when_already_so(self):
        self.assertIsNone(core.plan(tv_route(True, [fx.OFFICE]), {fx.OFFICE}, True))
        self.assertIsNone(core.plan(tv_route(False, [fx.SONOS]), {fx.OFFICE}, False))
        self.assertIsNone(core.plan(tv_route(False, [fx.OFFICE]), {fx.OFFICE}, False))

    def test_the_disabled_placeholder_is_never_read_as_on(self):
        self.assertEqual(core.tv_state(tv_route(False, [fx.OFFICE]), [fx.OFFICE]), "off")
        self.assertEqual(core.tv_state(tv_route(True, [fx.OFFICE]), [fx.OFFICE]), "on")
        self.assertEqual(core.tv_state(tv_route(True, [fx.MASTER]), [fx.OFFICE]), "off")

    def test_a_tv_with_two_clients_is_mixed_until_both_are_listed(self):
        self.assertEqual(core.tv_state(tv_route(True, [fx.OFFICE]), [fx.OFFICE, fx.SONOS]), "mixed")


class RouteProblemTests(SimpleTestCase):
    def test_the_recorded_shape_passes(self):
        self.assertIsNone(core.route_problem(tv_route(False), cfg(), CONF, MAPPED))
        self.assertIsNone(core.route_problem(tv_route(True, [fx.OFFICE, fx.MASTER]), cfg(), CONF, MAPPED))

    def test_a_missing_or_replaced_route_is_refused(self):
        self.assertEqual(core.route_problem(None, cfg(), CONF, MAPPED), "missing")
        self.assertEqual(core.route_problem(tv_route(_id=fx.OTHER_ID), cfg(), CONF, MAPPED), "shape")

    def test_a_repurposed_route_is_refused(self):
        for change in ({"matching_target": "DOMAIN"}, {"domains": [{"domain": "netflix.com"}]},
                       {"ip_addresses": ["1.1.1.1"]}, {"regions": ["US"]}, {"enabled": "yes"}):
            with self.subTest(change=change):
                self.assertEqual(core.route_problem(tv_route(**change), cfg(), CONF, MAPPED), "shape")
        self.assertEqual(core.route_problem(tv_route(network_id="wan2"), cfg(), CONF, MAPPED), "interface")

    def test_non_client_targets_are_refused(self):
        r = tv_route(True, [fx.OFFICE])
        r["target_devices"].append({"network_id": fx.VLAN_NET, "type": "NETWORK"})
        self.assertEqual(core.route_problem(r, cfg(), CONF, MAPPED), "targets")
        r = tv_route(True, [fx.OFFICE])
        r["target_devices"][0]["extra"] = 1
        self.assertEqual(core.route_problem(r, cfg(), CONF, MAPPED), "targets")
        self.assertEqual(core.route_problem(tv_route(True, ["not-a-mac"]), cfg(), CONF, MAPPED), "targets")
        self.assertEqual(core.route_problem(tv_route(True, []), cfg(), CONF, MAPPED), "targets")

    def test_an_enabled_route_listing_a_foreign_client_is_refused(self):
        self.assertEqual(core.route_problem(tv_route(True, [fx.OFFICE, fx.SONOS]), cfg(), CONF, MAPPED), "foreign")
        # A network TV's MAC isn't a toggle TV's either.
        self.assertEqual(core.route_problem(tv_route(True, [fx.LIVING]), cfg(), CONF, MAPPED), "foreign")

    # --- CR1: the exact shape, the site's tunnel --------------------------------------------------
    def test_an_unknown_key_a_next_hop_or_the_kill_switch_is_refused(self):
        for change in ({"next_hop": "192.168.11.1"}, {"kill_switch_enabled": True}, {"fallback": "wan"},
                       {"interface": "wan2"}):
            with self.subTest(change=change):
                self.assertEqual(core.route_problem(tv_route(**change), cfg(), CONF, MAPPED), "shape")
        r = tv_route()
        del r["kill_switch_enabled"]
        self.assertEqual(core.route_problem(r, cfg(), CONF, MAPPED), "shape")

    def test_the_route_must_go_out_the_sites_tunnel_not_just_any_wireguard_client(self):
        other_wg = "11111111-2222-3333-4444-555555555555"
        self.assertEqual(core.route_problem(tv_route(network_id=other_wg), cfg(), CONF, MAPPED), "interface")
        moved = cfg()
        moved.iface_id = other_wg  # pinned for another tunnel, and the route was moved to match
        self.assertEqual(core.route_problem(tv_route(network_id=other_wg), moved, CONF, MAPPED), "interface")
        self.assertEqual(core.route_problem(tv_route(), moved, CONF, MAPPED), "interface")

    # --- CR2/CR5: the disabled placeholder ----------------------------------------------------------
    def test_a_disabled_route_may_keep_only_tvs_and_its_one_placeholder(self):
        self.assertIsNone(core.route_problem(tv_route(False, [fx.SONOS]), cfg(), CONF, MAPPED))
        self.assertIsNone(core.route_problem(tv_route(False, [fx.OFFICE]), cfg(), CONF, MAPPED))
        self.assertEqual(core.route_problem(tv_route(False, [fx.SONOS, fx.OUTLET]), cfg(), CONF, MAPPED), "foreign")
        no_placeholder = cfg()
        no_placeholder.placeholder_mac = ""
        self.assertEqual(core.route_problem(tv_route(False, [fx.SONOS]), no_placeholder, CONF, MAPPED), "foreign")

    def test_the_placeholder_is_foreign_once_the_route_is_enabled(self):
        self.assertEqual(core.route_problem(tv_route(True, [fx.SONOS]), cfg(), CONF, MAPPED), "foreign")
        self.assertEqual(core.route_problem(tv_route(True, [fx.OFFICE, fx.SONOS]), cfg(), CONF, MAPPED), "foreign")


class SiteConfTests(SimpleTestCase):
    def table(self, **changes):
        t = copy.deepcopy(fx.SITE_TABLES[fx.ROUTE])
        t.update(changes)
        return {fx.ROUTE: {k: v for k, v in t.items() if v is not None}}

    def test_the_sun_peaks_table_parses_with_its_tunnel_network_and_app(self):
        conf = siteconf.parse(self.table())[fx.ROUTE]
        self.assertEqual((conf.tunnel, conf.vlan_network, conf.app), (fx.IFACE, fx.VLAN_NET, "device_control"))

    def test_the_tunnel_is_required_and_ids_are_checked(self):
        for bad in ({"tunnel": None}, {"tunnel": "BDL to MI"}, {"vlan_network": "x"}, {"vlan_network": None},
                    {"app": "Device Control"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                siteconf.parse(self.table(**bad))

    def test_the_real_site_toml_names_the_recorded_ids(self):
        import tomllib

        from hub.site import SITES_DIR

        conf = siteconf.parse(tomllib.loads((SITES_DIR / "sunpeaks" / "site.toml").read_text())["network_routes"])
        self.assertEqual((conf[fx.ROUTE].tunnel, conf[fx.ROUTE].vlan_network), (fx.IFACE, fx.VLAN_NET))

    def test_sun_peaks_ships_every_tv_as_a_toggle(self):
        """Ruling on #82: no TV is permanently on the VPN network; "network" stays only as a fallback."""
        import tomllib

        from hub.site import SITES_DIR

        tables = tomllib.loads((SITES_DIR / "sunpeaks" / "site.toml").read_text())["network_routes"]
        conf = siteconf.parse(tables)[fx.ROUTE]
        self.assertEqual([(t.key, t.mode) for t in conf.tvs],
                         [(k, "toggle") for k in ("office", "master_bedroom", "basement_master", "living_room",
                                                  "games_room")])
        self.assertEqual(siteconf.parse(fx.SP_TABLES)[fx.ROUTE], conf)  # the fixture is the real file


class VlanTests(SimpleTestCase):
    def test_the_recorded_vlan_route_counts(self):
        self.assertTrue(core.vlan_ok(copy.deepcopy(fx.VLAN_ROUTE), cfg(), CONF))

    def test_usa_isnt_shown_when_the_vlan_route_is_off_or_changed(self):
        for change in ({"enabled": False}, {"network_id": "other"}, {"matching_target": "DOMAIN"},
                       {"target_devices": [{"network_id": "other", "type": "NETWORK"}]},
                       {"target_devices": [{"network_id": fx.VLAN_NET, "type": "NETWORK"},
                                           {"client_mac": fx.OFFICE, "type": "CLIENT"}]},
                       {"target_devices": [{"network_id": fx.VLAN_NET, "type": "NETWORK", "x": 1}]},
                       {"next_hop": "10.0.0.1"}, {"regions": ["US"]}, {"surprise": True},
                       {"_id": fx.OTHER_ID}):
            with self.subTest(change=change):
                self.assertFalse(core.vlan_ok({**copy.deepcopy(fx.VLAN_ROUTE), **change}, cfg(), CONF))
        self.assertFalse(core.vlan_ok(None, cfg(), CONF))


class TunnelTests(SimpleTestCase):
    def test_tunnel_state_is_read_for_the_pinned_interface_only(self):
        self.assertEqual(core.tunnel_state(fx.VPN_CONNECTIONS, CONF), "connected")
        down = [{**fx.VPN_CONNECTIONS[0], "status": "DISCONNECTED"}, fx.VPN_CONNECTIONS[1]]
        self.assertEqual(core.tunnel_state(down, CONF), "down")
        self.assertEqual(core.tunnel_state(fx.VPN_CONNECTIONS[1:], CONF), "unknown")
