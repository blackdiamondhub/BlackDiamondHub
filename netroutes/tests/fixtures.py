"""Recorded Sun Peaks UniFi answers (GET only, 2027-01-01; WAN addresses scrubbed) and a fake console.

``VLAN_ROUTE`` is "BDL to MI Route" exactly as the console returned it. ``TV_ROUTE`` is the route Stefan
makes for #82: the same shape as the reversible ``bdh-test-82`` route that was created, read back and
deleted on the real console (design comment on #82), disabled, with one placeholder client.
"""
import copy
import threading

from netroutes.unifi import UnifiError

ROUTE = "tvs_via_usa"
IFACE = "891e5dcc-5046-4b9f-b942-b3ea4654a81f"  # the "BDL to MI" WireGuard client
VLAN_NET = "a81e3a52-1608-416c-971e-a3a15d43ee68"  # "VPN to Mercer Island Network"
VLAN_ID = "38205c49-cb83-4901-a94f-e292df72f6b7"
TV_ID = "6770a1b2c3d4e5f600000082"
OTHER_ID = "6770a1b2c3d4e5f600000099"
PIN = "ab" * 32
KEY = "uk-TEST-not-a-real-key-7f3e9c"

OFFICE = "20:15:de:b4:17:ee"
MASTER = "00:7d:3b:0a:bc:8f"
BASEMENT = "04:cb:01:cf:e9:28"
LIVING = "4c:57:39:07:43:a7"
GAMES = "20:15:de:b4:17:f5"
SONOS = "80:4a:f2:8b:25:16"  # a harmless client: the placeholder Stefan picks when making the route

GAMES_WIFI = "c8:a6:ef:51:b2:be"  # the Games Room TV's Wi-Fi (rest/user + stat/alluser, 2027-01-02)

# The fallback shape: two TVs kept on the VPN network and shown read-only ("network"). Sun Peaks doesn't
# ship this any more (site.toml, ruling on #82); most tests use it to keep the fallback covered.
# SP_TABLES below is what Sun Peaks ships.
SITE_TABLES = {ROUTE: {
    "title": "TVs via USA", "console": "192.168.10.1", "tunnel": IFACE, "vlan_network": VLAN_NET,
    "app": "device_control",
    "tvs": [{"key": "office", "label": "Office"},
            {"key": "master_bedroom", "label": "Master Bedroom"},
            {"key": "basement_master", "label": "Basement Master"},
            {"key": "living_room", "label": "Living Room", "mode": "network"},
            {"key": "games_room", "label": "Games Room", "mode": "network"}],
}}

SP_TABLES = {ROUTE: {**SITE_TABLES[ROUTE], "tvs": [
    {"key": "office", "label": "Office"},
    {"key": "master_bedroom", "label": "Master Bedroom"},
    {"key": "basement_master", "label": "Basement Master"},
    {"key": "living_room", "label": "Living Room"},
    {"key": "games_room", "label": "Games Room"}]}}

VLAN_ROUTE = {
    "_id": VLAN_ID, "description": "BDL to MI Route", "domains": [], "enabled": True, "ip_addresses": [],
    "ip_ranges": [], "kill_switch_enabled": False, "matching_target": "INTERNET", "network_id": IFACE,
    "regions": [], "target_devices": [{"network_id": VLAN_NET, "type": "NETWORK"}],
}

TV_ROUTE = {
    "_id": TV_ID, "description": "TVs via USA", "domains": [], "enabled": False, "ip_addresses": [],
    "ip_ranges": [], "kill_switch_enabled": False, "matching_target": "INTERNET", "network_id": IFACE,
    "regions": [], "target_devices": [{"client_mac": SONOS, "type": "CLIENT"}],
}

VPN_CONNECTIONS = [
    {"network_id": IFACE, "type": "wireguard-client", "status": "CONNECTED"},
    {"network_id": "a9430ef8-56dd-4c2a-9831-b74e8bdbf7eb", "type": "ipsec-vpn", "status": "CONNECTED"},
]

DEFAULT_NET = "f00a4d1e-d32f-4563-bf56-fd580ad9b95b"
OUTLET = "80:64:7c:5a:b0:98"  # a PDU "TV Outlet" plug: on the TV's switch, but not a TV (dev_cat 53)


def _c(name, mac, ip, wired, uplink, net=DEFAULT_NET, tv=True):
    return {"name": name, "mac": mac, "ip": ip, "type": "WIRED" if wired else "WIRELESS", "uplink": uplink,
            "network_id": net, "tv": tv}


# What Console.clients() makes of the recorded stat/sta (STAT_STA below).
CLIENTS = [
    _c("Samsung Frame TV - Basement Master", BASEMENT, "192.168.10.175", True, "Master Basement AP"),
    _c("Office TV", OFFICE, "192.168.10.124", True, "Office TV Switch"),
    _c("Master Bedroom TV", MASTER, "192.168.10.174", True, "Master Bedroom TV Switch"),
    _c("Living Room TV", LIVING, "192.168.11.138", True, "Living Room TV Switch", VLAN_NET),
    _c("Games Room TV", GAMES, "192.168.11.131", True, "Games Room Switch", VLAN_NET),
    _c("Sonos Era 300 - Left", SONOS, "192.168.10.10", False, "Dining Room AP", tv=False),
    _c("Office TV Outlet", OUTLET, "192.168.10.120", False, "Office AP", tv=False),
]

# After the setup step that moves Living Room and Games Room to Default (their switch ports' native network,
# and the Games Room TV's Wi-Fi): every TV is a client the picker offers.
CLIENTS_DEFAULT = [
    *[c for c in CLIENTS if c["mac"] not in (LIVING, GAMES)],
    _c("Living Room TV", LIVING, "192.168.10.138", True, "Living Room TV Switch"),
    _c("Games Room TV", GAMES, "192.168.10.131", True, "Games Room Switch"),
    _c("Games Room TV", GAMES_WIFI, "192.168.10.203", False, "Games Room AP"),
]

# GET /proxy/network/api/s/default/stat/sta, recorded at Sun Peaks (GET only, 2027-01-02), trimmed to the
# fields Console.clients() reads, and two malformed rows. Row 1's MAC is upper-cased to test normalising.
STAT_STA = {"meta": {"rc": "ok"}, "data": [
    {"mac": "20:15:DE:B4:17:EE", "name": "Office TV", "hostname": "Samsung", "ip": "192.168.10.124",
     "is_wired": True, "last_uplink_name": "Office TV Switch", "network_id": DEFAULT_NET, "dev_cat": 47},
    {"mac": "4c:57:39:07:43:a7", "name": "Living Room TV", "hostname": "Samsung", "ip": "192.168.11.138",
     "is_wired": True, "last_uplink_name": "Living Room TV Switch", "network_id": VLAN_NET, "dev_cat": 47},
    {"mac": "80:4a:f2:8b:25:16", "name": "Sonos Era 300 - Left", "hostname": "SonosZP", "ip": "192.168.10.10",
     "is_wired": False, "last_uplink_name": "Dining Room AP", "network_id": DEFAULT_NET, "dev_cat": 52},
    {"mac": "80:64:7c:5a:b0:98", "name": "Office TV Outlet", "hostname": "lwip0", "ip": "192.168.10.120",
     "is_wired": False, "last_uplink_name": "Office AP", "network_id": DEFAULT_NET, "dev_cat": 53},
    {"mac": "not-a-mac", "name": "junk"},
    "not a dict",
]}


class FakeConsole:
    """The console's routes in memory. Records every call; ``fail`` maps a call name to an exception or a
    callable run in its place (once, unless ``sticky``)."""

    def __init__(self, routes=None, conns=None, clients=None):
        self.routes = copy.deepcopy(routes if routes is not None else [VLAN_ROUTE, TV_ROUTE])
        self.conns = copy.deepcopy(conns if conns is not None else VPN_CONNECTIONS)
        self.clients_ = copy.deepcopy(clients if clients is not None else CLIENTS)
        self.calls = []
        self.puts = []
        self.fail = {}
        self.opened = 0
        self.lock = threading.Lock()
        self.on_put = None  # called with the body before it is applied (tests block here)
        self.on_get = None
        self.after_put = None  # called once the body is applied (before the answer)
        self.deadline = None  # set by core like Console.deadline (the status op bounds each read)

    # --- what core.console() returns ---------------------------------------------------------------
    def __call__(self, *args, **kwargs):
        with self.lock:
            self.opened += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def _maybe_fail(self, name):
        action = self.fail.pop(name, None)
        if action is None:
            return False
        if isinstance(action, BaseException):
            raise action
        action()
        return True

    def traffic_routes(self):
        with self.lock:
            self.calls.append("GET routes")
        if self.on_get:
            self.on_get()
        self._maybe_fail("traffic_routes")
        with self.lock:
            return copy.deepcopy(self.routes)

    def put_traffic_route(self, body):
        with self.lock:
            self.calls.append("PUT route")
            self.puts.append(copy.deepcopy(body))
        if self.on_put:
            self.on_put(body)
        apply_after = self.fail.pop("put_after", None)
        if self._maybe_fail("put_traffic_route"):
            return {}
        with self.lock:
            self._apply(body)
        if self.after_put:
            self.after_put()
        if apply_after is not None:
            raise apply_after  # applied, but the answer was lost
        return copy.deepcopy(body)

    def _apply(self, body):
        if not body.get("target_devices"):
            raise UnifiError("unifi_http_400")  # UniFi refuses an empty list
        for i, r in enumerate(self.routes):
            if r["_id"] == body["_id"]:
                self.routes[i] = copy.deepcopy(body)

    def vpn_connections(self):
        with self.lock:
            self.calls.append("GET vpn")
        self._maybe_fail("vpn_connections")
        return copy.deepcopy(self.conns)

    def clients(self):
        with self.lock:
            self.calls.append("GET clients")
        self._maybe_fail("clients")
        return copy.deepcopy(self.clients_)

    # --- helpers ---------------------------------------------------------------------------------
    def route(self, rid=TV_ID):
        return next(r for r in self.routes if r["_id"] == rid)

    def macs(self, rid=TV_ID):
        return sorted(t["client_mac"] for t in self.route(rid)["target_devices"])

    def writes(self):
        return [c for c in self.calls if c.startswith("PUT")]
