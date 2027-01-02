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
From this release every TV is a toggle (site.toml lists none as `network`), so they move to Default.
The picker only offers a client UniFi sees on Default, so each TV moves before it is mapped. Do it in
this order; each step says how to undo it.

**A. Save the rollback data first (nothing changed yet).**

1. UniFi backup: `cmd/backup`, download and keep the `.unf`.
2. Save the JSON, to one dated folder, of:
   - "BDL to MI Route" (v2 `trafficroutes`) and the pinned TV route;
   - the `port_overrides` of the Living Room TV Switch and the Games Room Switch (legacy `rest/device/<id>`),
     with each TV's port number;
   - the Wi-Fi the Games Room TV joins ("bdl to mi", `rest/wlanconf`) and its `rest/user` entries for
     `20:15:de:b4:17:f5` and `c8:a6:ef:51:b2:be` (fixed IP, network);
   - the Living Room TV's `rest/user` entry (`4c:57:39:07:43:a7`) and the Frame TV SNAT rule (v2 `nat`,
     `04028d67-…`);
   - the Frame app's Living Room TV address (192.168.11.138) and pairing state.
3. Check Settings → Network routes shows the route pinned, the key saved and changes allowed, and that
   every TV's toggle is off.

**B. Living Room.**

4. DHCP reservation on Default for `4c:57:39:07:43:a7`, then set the Living Room TV Switch port's native
   network to Default. Wait for the TV to show in UniFi on Default. *Undo:* put back the saved port
   override and reservation.
5. Settings → Network routes → TVs → Living Room: pick its client, Save, with the toggle still off.
6. Frame app: set the Living Room TV's new Default address. **Keep the SNAT rule** for now.

**C. Games Room, one interface at a time, toggle off.** The wired MAC may not be in `stat/sta` while the
TV is on Wi-Fi, so don't pick both at once.

7. Wired: reservation on Default for `20:15:de:b4:17:f5`, set the Games Room Switch port to Default, and
   bring the TV up on the cable. When UniFi shows it on Default, pick it as Games Room's first client and
   Save. If UniFi can't identify it (not listed, or no TV flag), stop here and undo step 7 from the saved
   port override.
8. Wi-Fi: reservation on Default for `c8:a6:ef:51:b2:be`, move the TV's Wi-Fi to a Default SSID, and
   when UniFi shows it, pick it as the second client and Save. If it can't be identified, leave the
   first mapping as saved, put the Wi-Fi back from the saved JSON, and carry on wired only.

**D. Turn them on and verify, before touching SNAT.**

9. Controls → TVs: turn Living Room and Games Room on. The note must read "On." (or "On. Restart
   streaming apps.") from a read-back. Between steps 4 and 9 these two use the local internet.
10. Check the egress on each TV: a US-only streaming app, or an IP-check page in the TV's browser on a
    fresh connection, shows a US address (Mercer Island's). Also check the route's client list in UniFi.
11. Frame: with the TV on Default, pair again if asked, then upload one piece of art from the hub and see
    it on the TV.
12. Only once 11 passes: remove the Frame SNAT rule (it was only for 192.168.11.138), then upload once
    more. If art fails without it, put the rule back from the saved JSON and stop.
13. Leave "BDL to MI Route" (the VLAN route) and the "bdl to mi" SSID as they are; other devices use them.

**Rollback of this setup** (any step): turn the two toggles off (or Stop everything), restore each port
override, Wi-Fi and reservation from the saved JSON, set the Frame app back to 192.168.11.138, and POST
the saved SNAT rule back if it was removed. The TVs then get USA internet from the VLAN again, as before.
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
