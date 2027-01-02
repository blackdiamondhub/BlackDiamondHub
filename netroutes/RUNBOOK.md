# Network routes: stop, rollback and recovery

For the Sun Peaks "TVs via USA" route (device_control #82). The hub only ever changes the one UniFi traffic
route pinned on Settings → Network routes, and only to add or remove the mapped TVs' MACs.

## What the hub touches, and what it never touches

| Touched (only through `netroutes.core`) | Never touched |
|---|---|
| The pinned TV route (its `enabled` flag and CLIENT list) | "BDL to MI Route" (the VLAN route): read only |
| | The WireGuard client/server, IPsec site-to-site, firewall policies, the Frame TV SNAT, networks and ports |

## Stop everything (normal path)

1. Settings → Network routes → **Turn all TVs off and stop**.
   The fence is committed first (no ticket minted before it can act), then the route is disabled and
   read back.
2. The page must say **"Stopped. Every TV's "Internet via USA" is off…"**. If it says "UniFi didn't
   confirm", press **Check again**. If it still isn't confirmed, turn the route off in UniFi (Settings →
   Routing → Traffic Routes → the TV route → off), then **Check again** until it says the route is off.
3. "Stopping" that never finishes (the hub restarted mid-stop) reads as *not confirmed*: do step 2.

## Before rolling back hub or app code

1. Do **Stop everything** above and wait for "the TV route is off" (read back). Don't roll back while it
   says "not confirmed": an older hub without netroutes can't turn the route off again.
2. Roll back (hub: `HUB_IMAGE_TAG=sha-<commit>`; app: install the previous version).
3. In UniFi, check the TV route is still off. Leave it there (off) or delete it; both are safe.

## If the hub is down or unreachable

1. In UniFi (Control Plane → Integrations) **revoke the API key** the hub uses, so nothing can change the
   route while you work.
2. Turn the TV route off in UniFi and reload the route list to confirm it shows off.
3. Leave the VLAN route, firewall, IPsec and SNAT alone. The Living Room and Games Room keep their
   USA internet through the VLAN as before.
4. When the hub is back: save a new key on Settings → Network routes; changes stay stopped until
   **Allow changes again**.

## Recovering from "The TV route was changed in UniFi"

The hub refuses to write to a route that isn't the exact shape it pinned (only known keys, Internet,
no lists, no next hop, kill switch off, out the site's tunnel, only TV MACs plus the one placeholder
while off). Fix the route in UniFi to that shape, or create a new one (off, one placeholder device) and
pick it under Routes. Re-pinning is refused while the old route is still on.
