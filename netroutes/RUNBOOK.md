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
   network to Default. Wait for the TV to show in UniFi on Default. If it doesn't, do the **full rollback**
   below.
5. Settings → Network routes → TVs → Living Room: pick its client, Save, with the toggle still off.
6. Frame app: set the Living Room TV's new Default address. **Keep the SNAT rule** for now.

**C. Games Room, one interface at a time, toggle off.** The wired MAC may not be in `stat/sta` while the
TV is on Wi-Fi, so don't pick both at once. From here on the Games Room TV must **never rejoin the
"bdl to mi" SSID**: on that network it gets USA internet from the VLAN whatever its toggle says. Before
step 7, make it forget "bdl to mi" (TV network settings), or turn its Wi-Fi off.

7. Wired: reservation on Default for `20:15:de:b4:17:f5`, set the Games Room Switch port to Default, and
   bring the TV up on the cable. When UniFi shows it on Default, pick it as Games Room's first client and
   Save. If UniFi can't identify it (not listed, or no TV flag), do the **full rollback** below (not just
   the port: the reservation and Living Room have moved too).
8. Wi-Fi: reservation on Default for `c8:a6:ef:51:b2:be`, join the TV to a Default SSID, and when UniFi
   shows it there, pick it as the second client and Save.
   **If the Wi-Fi client can't be identified, go wired only:** turn the TV's Wi-Fi off (it must not go
   back to "bdl to mi"; leave the saved Wi-Fi JSON unused), keep the second picker on "No second client",
   and check in UniFi that the TV's **active** connection is the wired `20:15:de:b4:17:f5` on Default,
   with no Wi-Fi session for `c8:a6:ef:51:b2:be` on any network. If it can't stay wired on Default, do
   the **full rollback**.

**D. Check egress OFF then ON, before touching SNAT.** For each TV (Living Room and Games Room, wired
only or not), on a fresh connection each time (an IP-check page in the TV's browser, or a US-only
streaming app after restarting it):

9. Toggle **off** (as mapped): egress is **Canadian** (Sun Peaks' address). A US address here means the
   TV still reaches the VLAN some other way (e.g. the old SSID): stop and do the **full rollback**.
10. Controls → TVs: turn it **on**. The note must read "On." (or "On. Restart streaming apps.") from a
    read-back, and UniFi's route client list shows its MAC(s). Egress is now **US** (Mercer Island's).
    If not, do the **full rollback**. Between steps 4 and 10 these two use the local internet.
11. Frame: with the Living Room TV on Default, pair again if asked, then upload one piece of art from the
    hub and see it on the TV.
12. Only once 11 passes: remove the Frame SNAT rule (it was only for 192.168.11.138), then upload once
    more. If art fails without it, put the rule back from the saved JSON and stop.
13. Leave "BDL to MI Route" (the VLAN route) and the "bdl to mi" SSID as they are; other devices use them.

**Full rollback of this setup** (from any step above), in this order:

1. **Confirm the TV route is off first.** Do **Stop everything** below and wait until the page says the
   route is off from a fresh read (`enabled: false`, or the route gone). If it stays "not confirmed",
   use its manual fallback (turn the route off in UniFi, then **Check again**) until it does. Don't touch
   ports or Wi-Fi while the route may still be on: a TV back on the VLAN with a live route has two paths.
   Changes now stay stopped.
2. Restore from the saved JSON: each switch's `port_overrides`, the Games Room TV's Wi-Fi ("bdl to mi"
   again, only now), and the `rest/user` reservations (delete the temporary Default ones). Set the Frame
   app back to 192.168.11.138, and POST the saved SNAT rule back if it was removed.
3. Check the two TVs get USA internet from the VLAN again, as before the cutover.
4. **The cutover mappings stay in Settings and changes stay stopped** until the next attempt. They are
   harmless while stopped: nothing can turn the route on, and Living Room and Games Room then reach the
   USA from the VLAN, not the route. At the next attempt, reconcile them before **Allow changes again**:
   keep a mapping only if its MAC is the one UniFi shows on Default; otherwise set that TV's pickers to
   "None" / "No second client" and Save. If a Save is refused, leave changes stopped and fix the cause
   first (see the "changed in UniFi" section below).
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
