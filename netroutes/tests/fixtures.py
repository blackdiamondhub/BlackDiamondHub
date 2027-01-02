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

SITE_TABLES = {ROUTE: {
    "title": "TVs via USA", "console": "192.168.10.1",
    "tvs": [{"key": "office", "label": "Office"},
            {"key": "master_bedroom", "label": "Master Bedroom"},
            {"key": "basement_master", "label": "Basement Master"},
            {"key": "living_room", "label": "Living Room", "mode": "network"},
            {"key": "games_room", "label": "Games Room", "mode": "network"}],
}}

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

CLIENTS = [
    {"name": "Samsung Frame TV - Basement Master", "mac": BASEMENT, "ip": "192.168.10.175", "type": "WIRED",
     "uplink": "Master Basement AP"},
    {"name": "Office TV", "mac": OFFICE, "ip": "192.168.10.124", "type": "WIRED", "uplink": "Office TV Switch"},
    {"name": "Master Bedroom TV", "mac": MASTER, "ip": "192.168.10.174", "type": "WIRED",
     "uplink": "Master Bedroom TV Switch"},
    {"name": "Living Room TV", "mac": LIVING, "ip": "192.168.11.138", "type": "WIRED",
     "uplink": "Living Room TV Switch"},
    {"name": "Games Room TV", "mac": GAMES, "ip": "192.168.11.131", "type": "WIRED", "uplink": "Games Room Switch"},
    {"name": "Sonos Era 300 - Left", "mac": SONOS, "ip": "192.168.10.10", "type": "WIRELESS", "uplink": ""},
]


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
        return copy.deepcopy(self.clients_)

    # --- helpers ---------------------------------------------------------------------------------
    def route(self, rid=TV_ID):
        return next(r for r in self.routes if r["_id"] == rid)

    def macs(self, rid=TV_ID):
        return sorted(t["client_mac"] for t in self.route(rid)["target_devices"])

    def writes(self):
        return [c for c in self.calls if c.startswith("PUT")]
