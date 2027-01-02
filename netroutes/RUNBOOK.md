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
The picker offers the TV clients UniFi sees now. Only **new** picks leave out the legacy VPN VLAN: a saved
mapping (e.g. one kept after a rollback) is still shown even if that client is on the legacy VLAN, and
nothing checks that a client is on Default. So check Default in UniFi before each Save. Each TV moves before it is mapped.
The agent does everything except the steps marked **[at the TV]**, which need a person at the TV
(Stefan or whoever is there); the agent pauses and hands them the checklist in section D. Any failed or
inconclusive check means the **full rollback** at the end of this section.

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
   - the Frame app's Living Room TV address (192.168.11.138) and pairing state;
   - **[at the TV]** which Wi-Fi each of the two TVs is joined to now, and whether its Wi-Fi is on (the
     TV's own saved networks can't be restored from UniFi JSON).
3. Check Settings → Network routes shows the route pinned, the key saved and changes allowed, and that
   every TV's toggle is off.

**B. Living Room (agent).**

4. DHCP reservation on Default for `4c:57:39:07:43:a7`, then set the Living Room TV Switch port's native
   network to Default. Wait for UniFi to show the TV on Default. If it doesn't, do the **full rollback**.
5. Settings → Network routes → TVs → Living Room: pick its client, Save, with the toggle still off.
   Don't change the Frame app or SNAT yet (section E).

**C. Games Room, one interface at a time, toggle off.** The wired MAC may not be in `stat/sta` while the
TV is on Wi-Fi, so don't pick both at once. On the "bdl to mi" SSID the TV gets USA internet from the
VLAN whatever its toggle says, so it must never rejoin it.

   **Precondition for step 6 [at the TV]:** the person at the TV confirms they have the "bdl to mi"
   Wi-Fi password, or another way to rejoin it, and stays until the setup passes or is rolled back. Never
   write the password in the issue or this runbook. Without it, **don't forget** the network: turn the
   TV's Wi-Fi off, keep it off, and go wired only (skip step 8). If wired then fails, the rollback restores
   the port only for this TV (its saved Wi-Fi is intact; turning Wi-Fi back on rejoins "bdl to mi").
6. **[at the TV]** On the Games Room TV, **forget** the "bdl to mi" network (turning Wi-Fi off isn't
   enough: it would rejoin when Wi-Fi comes back). If it can't be forgotten, turn Wi-Fi off, leave it off,
   and use only the wired path (skip step 8).
7. Agent, wired: reservation on Default for `20:15:de:b4:17:f5`, set the Games Room Switch port to
   Default. Once UniFi shows the wired client on Default, pick it as Games Room's first client and Save.
   If UniFi can't identify it (not listed, or no TV flag), do the **full rollback**.
8. Wi-Fi, only if step 6 forgot the SSID: agent adds a reservation on Default for `c8:a6:ef:51:b2:be`;
   **[at the TV]** join the Default Wi-Fi; agent, once UniFi shows it on Default, picks it as the second
   client and Saves.
   **If the Wi-Fi client can't be identified, go wired only:** **[at the TV]** turn Wi-Fi off; the
   second picker stays on "No second client". The agent checks in UniFi that the TV's **active**
   connection is the wired `20:15:de:b4:17:f5` on Default, with no Wi-Fi session for
   `c8:a6:ef:51:b2:be` on any network. If it can't stay wired on Default, do the **full rollback**.

**D. Pause: egress checklist for the person at the TV.** The agent stops here and hands over this list.
Both TVs must pass all four checks **positively**. Anything else (a US address with the toggle off, a
Canadian one with it on, no internet, a page that won't load, or a result that isn't clear) means the
**full rollback**. A US-only streaming app that fails to play is not proof of Canada: use an IP-check page.

> For **Living Room**, then **Games Room**:
> 1. The agent confirms the TV's toggle is **off** in Controls → TVs.
> 2. **[at the TV]** Close and reopen the browser (a fresh connection), open an IP-check page (e.g.
>    `ifconfig.co` or a "what is my IP" search). It must show **Canada / Sun Peaks**. Report what it says.
> 3. The agent turns the toggle **on**; the note must read "On." or "On. Restart streaming apps." and
>    UniFi's route client list must show the TV's MAC(s).
> 4. **[at the TV]** Close and reopen the browser, load the IP-check page again. It must show the **USA / Mercer
>    Island**. Report what it says. Restart any streaming app.

**E. Frame and SNAT, only after both TVs passed D.**

9. Agent: set the Frame app's Living Room TV address to its Default address. **[at the TV]** accept the
   pairing prompt if it appears. Agent uploads one piece of art from the hub; **[at the TV]** confirm it
   shows on the TV.
10. Only once 9 passes: remove the Frame SNAT rule (it was only for 192.168.11.138), then upload once
    more (**[at the TV]** confirm it shows). If art fails without it, put the rule back from the saved JSON and stop.
11. Leave "BDL to MI Route" (the VLAN route) and the "bdl to mi" SSID as they are; other devices use them.

**Full rollback of this setup** (from any step above), in this order:

1. **Confirm the TV route is off first.** Do **Stop everything** below and wait until the page says the
   route is off from a fresh read (`enabled: false`, or the route gone). If it stays "not confirmed",
   use its manual fallback (turn the route off in UniFi, then **Check again**) until it does. Don't touch
   ports or Wi-Fi while the route may still be on. Changes now stay stopped.
2. Agent restores from the saved JSON: each switch's `port_overrides` and the `rest/user` reservations
   (delete the temporary Default ones). POST the saved SNAT rule back if it was removed, and set the
   Frame app back to 192.168.11.138.
3. **[at the TV]** Restore each TV's own Wi-Fi as recorded in step 2: if the Games Room TV used
   "bdl to mi" before, rejoin it (with the password confirmed before step 6, if it was forgotten) and turn Wi-Fi back on.
   The UniFi JSON can't do this. Accept the Frame pairing prompt on the Living Room TV if it appears.
4. Check **[at the TV]**: both TVs get USA internet from the VLAN again (the IP-check page), and an art
   upload from the hub shows on the Living Room TV. If pairing was lost, pair it again from the Frame app.
5. **The cutover mappings stay in Settings and changes stay stopped** until the next attempt. They are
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
