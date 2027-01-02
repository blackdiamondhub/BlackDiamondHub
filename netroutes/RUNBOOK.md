# Network routes: stop, rollback and recovery

For the Sun Peaks "TVs via USA" route (device_control #82). The hub only ever changes the one UniFi traffic
route pinned on Settings → Network routes, and only to add or remove the mapped TVs' MACs.

## What the hub touches, and what it never touches

| Touched (only through `netroutes.core`) | Never touched |
|---|---|
| The pinned TV route (its `enabled` flag and CLIENT list) | "BDL to MI Route" (the VLAN route): read only |
| | The WireGuard client/server, IPsec site-to-site, firewall policies, the Frame TV SNAT, networks and ports |

## First setup at Sun Peaks (every TV a toggle)

Living Room and Games Room used to get USA internet from being on the "VPN to Mercer Island" network.
From this release every TV is a toggle (site.toml lists none as `network`), so they move to Default:

1. UniFi backup (`cmd/backup`, keep the `.unf`) and save the JSON of "BDL to MI Route".
2. DHCP reservations on Default for the Living Room TV (wired `4c:57:39:07:43:a7`) and the Games Room TV
   (wired `20:15:de:b4:17:f5`, Wi-Fi `c8:a6:ef:51:b2:be`).
3. Move both TVs to Default: the Living Room TV Switch and Games Room Switch ports' native network, and
   the Games Room TV's Wi-Fi to a Default SSID. Update the Frame app's Living Room TV address, and
   remove the Frame SNAT rule (it was only for 192.168.11.138).
4. Settings → Network routes → TVs: pick Living Room's client, and both of Games Room's. The picker only
   offers a TV once UniFi sees it on Default, so this has to come after step 3.
5. Controls → TVs: turn both on straight away. Between steps 3 and 5 they use the local internet.
6. Leave "BDL to MI Route" (the VLAN route) and the "bdl to mi" SSID as they are; other devices use them.

## Stop everything (normal path)

1. Settings → Network routes → **Turn all TVs off and stop**.
   The fence is committed first (no ticket minted before it can act), then the route is disabled and
   read back.
2. The page must say **"Stopped. "Internet via USA" is off for …"**, and only once a fresh read shows the
   route off (Controls and Settings both report the stop from the route as read now, never from what
   the stop recorded). If it says "UniFi didn't
   confirm", press **Check again**. If it still isn't confirmed, turn the route off in UniFi (Settings →
   Routing → Traffic Routes → the TV route → off), then **Check again** until it says the route is off.
3. "Stopping" that never finishes (the hub restarted mid-stop) reads as *not confirmed*: do step 2.

## Before rolling back hub or app code

1. Do **Stop everything** above and wait for "the TV route is off" (read back). Don't roll back while it
   says "not confirmed": an older hub without netroutes can't turn the route off again.
2. Roll back (hub: `HUB_IMAGE_TAG=sha-<commit>`; app: install the previous version).
3. In UniFi, check the TV route is still off. Leave it there (off) or delete it; both are safe.
4. Every TV now uses the local internet, Living Room and Games Room included. To give those two USA
   internet without the hub, move them back the way they were: their ports' native network (and the
   Games Room Wi-Fi) to "VPN to Mercer Island", the Frame app's Living Room address back to
   192.168.11.138, and the SNAT rule back from the saved JSON.

## If the hub is down or unreachable

1. In UniFi (Control Plane → Integrations) **revoke the API key** the hub uses, so nothing can change the
   route while you work.
2. Turn the TV route off in UniFi and reload the route list to confirm it shows off.
3. Leave the VLAN route, firewall, IPsec and SNAT alone. With the route off, every TV uses the local
   internet; a TV still on the "VPN to Mercer Island" network (none at Sun Peaks since every TV became a
   toggle) keeps its USA internet through the VLAN.
4. When the hub is back: save a new key on Settings → Network routes; changes stay stopped until
   **Allow changes again**.

## Recovering from "The TV route was changed in UniFi"

The hub refuses to write to a route that isn't the exact shape it pinned (only known keys, Internet,
no lists, no next hop, kill switch off, out the site's tunnel, only TV MACs plus the one placeholder
while off). Fix the route in UniFi to that shape, or create a new one (off, one placeholder device) and
pick it under Routes. Re-pinning is refused while the old route is still on.
