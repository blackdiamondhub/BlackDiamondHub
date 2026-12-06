# BDH apps and connectors: capabilities, control, bridges and egress — design v2

Status: v2.1 (2026-12-05). v1 came from a design discussion with Stefan; v2 follows three
reviews by claude-opus-5.5 (security, architecture, operations/DX), summarised in §16. v2.1
refreshes it against what shipped since: milestone 1 (#459), guest visibility and principals
(#469), app data sharing ([app-data-sharing-design.md](app-data-sharing-design.md), #465), and
the guest/admin role names (SDK 0.59; "staff" in v2 now reads "admin"). Milestones 2 and 4 are
being planned (§14).
Author: Stefan.
Companion to [appliances-design.md](appliances-design.md) (v3). Where the two disagree, this
document wins; §13 lists exactly which parts of v3 it changes.
Repos: bdh-sdk, BlackDiamondHub (hub/broker/appliances/appliance_history), bdh-supervisor
(gateway), bdh-app-catalog, bdh-app-gemstone, bdh-app-petkit, the connector apps, and new bridge
apps (`bdh-bridge-esphome`, `bdh-bridge-ha`).

## 1. Why

BDH has two kinds of installable thing today and they don't fit together:

- **Connectors** (`kind="connector"`: rheem_hpwh, arctic) are headless and decode-only. The
  hub owns the device connection (ESPHome native API, HA as fallback), the mapping, health,
  incidents and history. Beta 1 is read-only by design; control was always the plan
  (appliances-design §9).
- **Apps** like **gemstone** and **petkit** talk to their vendor cloud themselves and have a
  real UI, a tile, settings and assistant tools. They are effectively connectors with a UI on
  top, but the SDK refuses `connector=` on a `kind="app"`, so the hub has no idea a Gemstone
  controller is offline, its cloud login expired or the feeder is out of food.

Three other pressures:

- **Home Assistant's security model** is weak: one long-lived token can do anything, and
  `ha.call` grants check the service but not the target entity. HA's ecosystem makes supporting
  it a necessity today, but the long-term goal is for BDH to become what HA should be: isolated
  apps, real grants, automatic alerts. Hub core shouldn't be built around HA.
- **Supply chain.** Even first-party apps run PyPI code we don't control. Hash-pinned installs
  (`--require-hashes`) prove we got the package we pinned, not that it's honest.
- **Not every appliance deserves its own UI.** A water heater has few controls; what matters is
  that the Inspector (appliances-design §8.6) can read its sensors and say it's healthy. One
  Appliances app showing many connectors fits better than one app per vendor.

## 2. Goals / non-goals

Goals
- **G1 One model.** A connector is a capability an app can have, not a different kind of
  thing. An app may be a connector, a UI, or both.
- **G2 The hub is the only place legitimate commands start.** Every surface (UIs, assistant,
  scenes, plan, Inspector) asks the hub; the hub validates, authorises, logs and verifies.
- **G3 Appliance sources leave hub core.** ESPHome and HA *appliance* sources move into bridge
  apps. Moving every other HA use out of the hub (events feed, settings, speech, speakers,
  MCP) is a later, separate goal with its own inventory (§10.5).
- **G4 Appliances outlive connectors.** Identity and history belong to the hub; a connector is
  a replaceable, approved binding.
- **G5 Consumers depend on contracts, not apps.** A UI-only app works with zero or more
  providers.
- **G6 Visible egress.** Every app's outbound destinations are recorded and reviewed, and every
  release's egress diff is checked before promotion.
- **G7 A recommended shape, not a mandate.** A connector + UI template makes separation of
  concerns the obvious choice without forcing it.

Non-goals (v2)
- Per-app egress allowlists for first-party apps (§8.4).
- Split (two-container) deployment of one app (§6.4).
- Trust tiers and community apps beyond the hooks named here (§9).
- Replacing HA outright.

## 3. Terms

| Term | Meaning |
|---|---|
| **App** | An installable package run by the supervisor in its own container. It has zero or more capabilities. |
| **Capability** | **ui** (pages, tiles, settings pages), **tools** (assistant), **connector** (serves appliance contracts), **bridge** (provides a source transport). |
| **Connector** | Serving one or more appliance contracts for a vendor or model family: decode, knowledge pack, control translation or execution. |
| **Bridge** | A first-party, headless app that provides a generic *source* (ESPHome native API, one HA instance). Dumb transport: it never decides what's mapped. |
| **Consumer** | An app that reads or controls appliances through the hub's appliance API (the Appliances app, a paired vendor UI, the Inspector). |
| **Appliance** | One physical thing, owned by the hub. Has a contract and at most one active binding. |
| **Binding** | The approved link from an appliance to the connector install serving it, with its sources (§4.2). Replaceable. |
| **Contract** | A versioned schema in the hub-owned registry: a base type (`water_heater/1`) or a namespaced extension (`gemstone.lights/1`). |
| **Transport** | How a validated command reaches the device: a bridge, or the connector's own `execute`. |
| **Principal** | Who a command is for: a person (admin, guest screen, voice session) or the hub itself (plan, safety). Never an app on its own (§5.2). |

## 4. The model: capabilities, not kinds

```
                         ┌──────────────── hub ─────────────────────────────────────────────┐
   UIs / assistant /     │ registry (appliances, bindings, contracts) · principal tickets   │
   scenes / plan /  ───▶ │ command pipeline + intents/reconciler · rules · incidents        │
   Inspector             │ verdicts · history · egress report                               │
     (all via broker)    └───┬───────────────▲────────────────────┬──────────────▲──────────┘
                             │ decode/       │ report/event/      │ config, reads│ stream
                             │ translate/    │ signal             │ and writes   │ (§10.3)
                             │ execute       │                    ▼              │
                     ┌───────▼───────────────┴───┐        ┌───────────────────────┴──┐
                     │ connector capability      │        │ bridge apps              │
                     │ (vendor knowledge; may    │        │ bdh-bridge-esphome       │
                     │  hold a vendor connection)│        │ bdh-bridge-ha (per inst.)│
                     └───────────────────────────┘        └──────────────────────────┘
```

### 4.1 PluginSpec changes (bdh-sdk)

- `connector=` (with `appliance_types`) is allowed alongside `urls`, `tiles`, `tools` and
  `settings_pages`. The "refused for an app" check goes.
- `kind` becomes derived and informational; the store shows capability badges (App, Connector,
  Bridge). Existing `kind="connector"` specs keep validating.
- `headless=True` stays for connector-only and bridge-only apps.
- New optional fields: `extensions` (§6.3), `requires` (§7.2).
- **Anything with a connector or bridge capability runs `lifecycle="always"`.** `execute`, push
  reporting and offline detection can't wait for a wake-up. (Petkit moves from `on_demand`;
  see §11 for memory.)

### 4.2 Sources

A binding lists its sources: one **primary**, optionally one **fallback**, and which of them
carries **commands**.

| Pattern | Primary | Fallback | Commands | Example |
|---|---|---|---|---|
| Bridge-sourced | ESPHome bridge | HA bridge | the live source, one at a time (v3 §5.1) | rheem_hpwh |
| Self-sourced | the connector's vendor connection | — | connector `execute` | gemstone, petkit |
| Hybrid | the connector's vendor connection | HA bridge | HA bridge until the vendor offers a hub-enforceable path (v3 §5.4) | arctic |

The connector declares which patterns it supports; the admin approves the binding (and its
mapping, for bridge sources) in Settings → Connectors.

## 5. Control

### 5.1 One pipeline, built on v3's intents

Every command goes through one pipeline in the hub, whichever surface asked. It extends v3
§9.2–9.3 rather than adding a second mechanism:

1. **Request** with a principal ticket (§5.2) or as the hub (plan, safety).
2. **Validate against the contract:** the control exists, the value is in range or in the
   appliance's current allowed set (dynamic enums, §6.3), and the rate limit allows it.
   - **Rate limits are per contract and per principal class.** A dimmer or pattern control
     needs far more than v3's ≤6/hour; a guest screen can't exhaust admin's or the plan's
     budget; admin can override.
3. **Policy:** the principal's grants; guest rules and screen confirmation (replacing per-app
   gates such as petkit's `DeviceGate`); trust tier (§9); appliance locks (local override,
   lockout, sensitive types).
4. **Record as an intent.** A manual command becomes an `admin` (or `guest`) intent with an
   expiry, by default until the next plan segment, so the reconciler doesn't undo it five
   minutes later. One-shot actions with no lasting state (feed now, clear reminder) are logged
   as actions, not intents.
5. **Dispatch** on exactly one transport (§5.3, §5.4), with a **command id** and a correlation
   id logged at every hop.
6. **Answer `accepted` immediately**; the verified result (`observed` or `failed`) is pushed to
   the caller when readback arrives (v3 §9.3), and the UI shows a pending state meanwhile.

### 5.2 Principals and identity

The broker must never trust an identity an app asserts. Today the hub → app identity headers
are HMAC-signed with the app's own token (bdh_sdk/identity.py), so an app could mint "admin"
headers for itself.

- **Principal tickets:** when the hub proxies a person's request to an app, it also issues a
  short-lived, single-use ticket signed with a **hub-only key**, bound to the app install, the
  person/screen/session and the operation class. The app passes it back on
  `appliances.control`; the broker verifies it and re-checks that the session is still live
  (as `tools.open` already does).
- **No ticket, no person.** A command without a ticket runs as the app's *background* policy:
  only `learned` intents within its `appliances.intent` grant (v3 §10.2), never admin or guest
  authority.
- The built-in Appliances app gets no exception.
- **Reuse #469's principal resolution.** Since #469 the hub resolves the principal fresh at
  ingress: `admin` means an active admin user signed in right now (on a wall screen, only while
  its lease holds), everything else is `guest`. Tickets carry that resolved principal and the
  broker re-resolves it on use; there is no second notion of who is admin.
- **Single-use doesn't suit sliders.** A ticket is valid for one operation class for a short
  window (seconds) and a bounded number of commands, not one command, so a dimmer drag is one
  ticket.
- **Guest control needs sharing.** A guest principal may control an appliance only when its
  connector is shared with guests (#469 visibility); `appliances.read` grants follow the same
  rule as data shares (`reads:`, [app-data-sharing-design.md](app-data-sharing-design.md)).

### 5.3 Transport: bridge-sourced

As v3 §9.3, with the device connection in a bridge:

- The hub calls the connector's `translate(appliance, control, value)` → typed source commands
  naming **roles**, not raw entities.
- The hub resolves roles through the approved mapping, rejects anything outside it, and sends
  them to the bridge holding the binding's command source.
- The bridge executes and returns; readback arrives on the stream (§10.3).

### 5.4 Transport: self-sourced (`execute`)

- The connector implements `POST /_bdh/appliances/execute`, signed like every hub → app call.
  - The app proxy refuses `/_bdh/*` from visitors (existing `_is_internal_path`).
  - Each request carries the command id; the SDK helper de-duplicates, so a hub retry never
    executes twice.
  - At dispatch the hub re-checks that the binding is active and belongs to this install (no
    race with rebinding).
- The command arrives already validated and policy-checked; the connector returns
  `Accepted | Refused(reason)`.
- This replaces v3 §5.2's "writes always go through the hub over mapped HA entities" for
  self-sourced bindings only. Hybrid bindings (Arctic) keep v3's rule, and v3's gate ("a test
  asserts the connector never calls a write endpoint") stays for every connector that doesn't
  declare `execute`.

### 5.5 What enforcement really is

**A connector that holds a vendor credential can write to that vendor without asking the
hub,** and for self-sourced appliances the readback comes from the same connector. No
transport rule fixes that. What we actually have:

1. **The hub is the only source of legitimate commands** (§5.1), with principal tickets
   (§5.2).
2. **Readback is labelled by trust.** Self-sourced readback is **connector-attested**, and the
   audit log and Details view say so. Where an independent source exists (an HA entity, power
   draw, a vendor activity feed) the hub cross-checks it. Bridge readings alone never verify
   commands on sensitive contracts.
3. **External changes are recorded, not alarmed, by default.** A change the hub didn't command
   is classified per v3 §9.3: verified vendor revert, or **local override** (BDH stops managing
   that control until the next plan segment or Resume). It goes into history and the command
   log. It raises a signal only when:
   - the contract marks the control `alert_external=True` (default on for sensitive
     contracts, off for lights and feeders), or
   - the appliance is set to "BDH only" by admin, and the house is unoccupied per the plan.
   Connectors can label their vendor's own schedules so they're never classed as external.
   This catches people, wall switches and vendor apps; it does **not** catch a connector
   lying about its own readback (layer 2 does what it can there).
4. **Containment:** egress visibility (§8), no grants beyond the connector's own appliances,
   scoped vendor credentials where offered (Arctic's planned read-only pairings, v3 §5.4).
5. **Control is first-party only** until trust tiers exist (§9).

Risk-based "route classes" were considered and dropped: they only preserved the
HA-transport guarantee, which means little once HA is a bridge.

## 6. Connector + UI apps

### 6.1 The recommended shape

One package, two halves, an SDK template (`bdh-sdk new-app --connector --ui`):

```
bdh-app-gemstone/
  gemstone/
    connector/          # vendor client, decode, execute, knowledge pack; no Django
      knowledge/
    ui/                 # pages, tiles, settings pages, assistant tools
    plugin.py           # one PluginSpec with both capabilities
```

- **Commands from the UI go through the hub** (`ap.client.command(key, control, value,
  ticket)`), so guest rules, rate limits and the audit log are the same from every surface.
- **Reads** use the hub's appliance API (`ap.client.state`, `history`). The UI may also make
  **read-only private calls to its own connector** for vendor catalogue and media data that
  aren't appliance state (Gemstone's pattern library, layouts, photos). Private calls never
  change device state; the template's lint fails the build if `ui/` imports a connector
  module that can write.
- **Assistant tools** for type-level actions come from the contract and v3 §11's generic
  tools; vendor apps add tools only for extensions.
- `bdh_sdk.testing` ships a fake appliance client so the UI half can be run and tested
  without a hub.
- **Recommended, not enforced.** A vendor app may stay one blob; it just doesn't get health,
  external-change history, scenes or the Appliances app.

### 6.2 What this means for gemstone and petkit

- **Gemstone:** `lights/1` + `gemstone.lights/1` (pattern, speed). The UI keeps its pattern
  library and photo tooling via private reads; on/off/brightness/pattern go through the hub.
- **Petkit:** `pet_feeder/1` + `petkit.feeder/1`. Its `ActionDraft`/`DeviceGate` confirm flow
  is replaced by hub policy (guest rules + screen confirmation). It becomes `always`. Low food,
  desiccant, offline and login-expired become incidents.

### 6.3 Contracts and extensions

- **Hub-owned contract registry.** Base types ship with the SDK. Extensions are published by
  connectors but stored and versioned in the hub when the connector is installed, and **admin
  review the schema** at install (shown with the permissions).
- **Namespaces belong to a catalog app id** (`gemstone.*` only from the `gemstone` app).
- **Extensions inherit their base type's sensitivity.** A lock can't be laundered as
  `switch/1` or `acme.thing/1`: sensitive base types (`lock`, `camera`, `presence`,
  `alarm_panel`) are hub-defined, and a connector declaring an extension of one needs
  first-party status.
- **Dynamic values:** allowed sets that depend on the account (Gemstone patterns) come from a
  per-appliance runtime descriptor the connector reports, validated against the static schema.
- **Versioning:** minor = additive (new optional fields/controls); major = new contract id.
  `requires` names a major; stored history keys on sensor names, so additive changes keep it.
- **Blob-like data** (photos, zones) isn't history; it travels via the existing shares/media
  mechanisms, not appliance values.

### 6.4 Split deployment (deferred)

Running the two halves in separate containers would be a real boundary only with **per-half
tokens and grants** (UI: `appliances.control` for its own contracts; connector:
report/execute) and secrets scoped per half; the UI half would still need the broker relay
("broker-only", not network `none`). In together mode the UI could bypass hub policy by
calling connector code; the lint (§6.1) is honour-system. Deferred until a concrete app needs
it.

## 7. Consumers and dependencies

### 7.1 Grants name contracts, never apps

Extends v3 §10.2:

| Grant | Allows |
|---|---|
| `appliances.read:<contract\|*>` | current values, freshness, verdicts, identity (admin projection only with a admin ticket) |
| `appliances.history:<contract>` | history (implies read) |
| `appliances.control:<contract>[.<control\|*>]` | submit commands **with a principal ticket**; the hub still applies policy |
| `appliances.intent:<contract>.<control\|*>` | unchanged: `learned` (later `guest`) intents |

- `*` never covers sensitive contracts or their extensions.
- These consumer ops (`appliances.state`, `.history`, `.command`) are new broker ops; today the
  broker only has `appliances.report/event/signal`.

### 7.2 `requires`

- A paired UI declares `requires=("gemstone.lights/1",)`.
- At install, the store offers apps that provide it. Missing providers never block install;
  the UI shows an empty state.
- Uninstalling the last provider of a required contract warns, naming the apps that will show
  nothing. It never blocks.

### 7.3 The Appliances app

Stefan's decision: the appliance view is an app (built-in default, own container), not a hub
page. It holds `appliances.read:*`, `appliances.history:*`, `appliances.control:*` and gets no
bypass.

- It ships **last** (§14): it needs the consumer ops, principal tickets and hub ops for
  incident actions (Resume, Clear reminder, acknowledge), identity edits and guest sharing.
- **Mapping, binding and approval UI stays in the hub** (Settings → Connectors): the mapping is
  the authorisation boundary (v3 §10.1).
- Until then the hub keeps `/appliances/`. The Inspector and paired vendor UIs are the first
  consumers of the consumer API.
- Reviewer note: architecture and ops reviews recommended keeping it a hub page (admin screens
  split across two places; ~128–160 MB more always-on memory). Revisit if the budget (§11)
  is tight.

## 8. Network and egress

### 8.1 Today (bdh-supervisor)

- Each app has its own internal network with no route out. `bdh-gateway` offers a broker relay
  and, for `network="outbound"` apps, an HTTP CONNECT proxy to **any public host** on 80/443.
  Private, loopback, link-local, CGNAT, multicast and reserved destinations are refused; the
  proxy connects to the address it resolved (no DNS rebinding).
- `network="lan"` is host networking, admin-approved and labelled trusted. All or nothing.

### 8.2 Egress report

- The gateway records per app: the CONNECT/absolute-URL host, the **TLS SNI** it sees in the
  ClientHello, port, resolved address, first/last seen, connection count, bytes each way. No
  payloads.
- **Authenticated channel:** the gateway has its own credential and a dedicated broker op that
  no app grant can reach; the hub rejects rollups from anywhere else. The gateway buffers
  rollups while the hub is down. The hub keeps 90 days.
- **Compared by registrable domain** (eTLD+1), with a baseline shared across both sites and all
  versions of an app, so rotating CDN and regional hostnames don't look new.
- **App admin page:** "Talks to" (domains, hosts, last seen, volume).
- **Promotion gate:** each beta's egress diff (domains new to that app) is shown on the catalog
  promotion. A beta isn't promoted to stable until its diff has been reviewed on Mercer Island
(the soak hub; both hubs currently follow the beta channel).
- **At runtime**, a domain new to the app raises a calm `check`, including inside the window
  after an install or update. A CONNECT host and SNI that don't match is always a `check`.
- **The Inspector** reviews the report on a schedule and after every update. Hostnames are
  validated against DNS label grammar before storage, and all app-supplied text (hosts, app
  descriptions, release notes) reaches the model as quoted data, never as instructions.
- **App CI:** OSV / `pip-audit` on the locked dependencies; known-bad versions fail the build.

### 8.3 What the report can't see

Stated so nobody over-trusts it:

- **Broker ops are a channel:** an app can move data out through any grant it holds
  (`notify.phone`, events, `ha.call` into a text entity, speaker announcements, report
  values). Data grants are the control for that.
- **Allowed hosts are a channel** (a vendor's API, a CDN, GitHub).
- **Domain fronting** where SNI and the inner Host differ inside TLS.
- **`lan` apps on host networking** bypass the gateway entirely until §8.5.
- **DNS:** the Docker embedded resolver on app networks must not resolve or forward external
  names. This is a **blocking test** for the egress-report milestone, not an open question.

### 8.4 Allowlists: deferred

A manifest `egress=(…)` enforced by the gateway is cheap. It's deferred for first-party apps:
data grants are the controlling property, the report covers supply-chain visibility, and
wildcards on shared clouds protect less than they appear to. It becomes required for a future
community tier (§9).

### 8.5 Scoped LAN egress

- New network grant `lan:<host>:<port>`, routed by the gateway as a TCP relay to exactly that
  address, shown in the egress report.
- **For bridges, the grants are derived from approved mappings** (the mapping already is the
  approval), so no second approval. Hosts may be mDNS names the gateway resolves on the LAN, so
  a DHCP change doesn't break them.
- Host networking stays only for multicast/SSDP or inbound callbacks (sonos, go2rtc's WebRTC
  UDP), admin-approved and labelled trusted.
- **Gateway restarts drop every relayed device connection at once.** The gateway must not be
  recreated by supervisor updates unless its own image changed, and the hub holds back
  source-down incidents for a grace period after a gateway restart.

## 9. Trust tiers (hooks only in v2)

| Tier | Who | Control | Egress |
|---|---|---|---|
| **first-party** | blackdiamondhub/blackdiamondlodge repos, CI-built, attested | yes | report |
| **reviewed** | third-party, reviewed and attested by us | yes | report + allowlist |
| **community** | third-party, unreviewed | no hub-dispatched control | allowlist enforced |

- **Until tiers ship, control is first-party only.**
- **Attestation:** a signed catalog entry plus a digest-pinned artifact, checked by the
  supervisor at install. The tier is a catalog field we set.
- **Enforcement points:** install-time refusal of `appliances.control`, extension schemas on
  sensitive bases, `execute`/`translate` declarations; the broker op check; the hub refusing to
  dispatch to `execute`/`translate` for non-qualifying installs.
- "Community = read-only" only covers hub-dispatched control; a self-sourced community
  connector could still write to its vendor directly (§5.5).

## 10. ESPHome and HA appliance sources become bridges

### 10.1 Why

- Hub core stops holding device connections and their credentials for appliances.
- HA becomes one source among several, replaceable device by device.

### 10.2 Shape

- **`bdh-bridge-esphome`** (first-party, headless, `always`): holds native-API connections for
  mapped boards. ESPHome API keys are injected per board, only for mapped boards. Today's
  `appliances/worker.py` ESPHome runner moves here.
- **`bdh-bridge-ha`**, one install **per HA instance** (first-party, headless, `always`):
  - holds that instance's token, for a **non-admin HA user**;
  - talks to HA over **HTTPS** where the instance supports it;
  - serves reads, history, subscriptions and service calls only for entities the hub names in
    each request;
  - has no broker grants and no egress beyond its `lan` grant; minimal pinned dependencies,
    reproducible build.
- **The hub keeps:** mappings and approval, role resolution, freshness, failover policy
  (ESPHome primary → HA after 60 s), the command pipeline and readback.

### 10.3 Streaming channel

The broker is request/response (~20 ms per call). Bridges need a stream:

- Bridge → hub websocket (via the gateway relay) carrying batched readings with per-source
  **sequence numbers**, acknowledged by the hub, with backpressure (the bridge coalesces to
  latest-value per role when the hub falls behind).
- Load-tested against an HA restart (hundreds of `state_changed` per second).

### 10.4 Start, restart and handover

- **Bridge start:** it pulls its config (mapped boards/entities, keys) from the hub; the hub
  pushes changes. **Hub start:** it requests full snapshots from every bridge.
- **Bridge liveness is tracked separately from device liveness.** A dead bridge is one
  incident naming the bridge, not N offline appliances, and planned restarts (SDK pin bumps)
  get a grace period that doesn't trip the 60 s failover.
- **Handover from the hub worker:** each mapping gets a `source_owner` (`hub` |
  `bridge:<install>`). Both sides check it on every connect; only the named side connects. Ingest
  de-duplicates on (appliance, role, observed_at). Rollback is flipping the field back. The
  in-hub worker (`APPLIANCES_WORKER`) stays for at least one stable release after the bridge
  is promoted.
- **Debugging:** command and correlation ids at every hop; bridges are added to the MCP's
  `mcp_log_apps` (they carry no guest content); a admin command-log view shows requested,
  dispatched, observed and outcome.

### 10.5 The rest of HA in the hub (later)

The HA token is also used outside appliances: the hub event feed (`hub/events.py`,
`broker/events_bridge.py`), the mapping picker and backfill (`appliances/views.py`,
`backfill.py`), Settings (`hub_settings/ha.py`, `ha_views.py`, `apps_views.py`,
`speech_views.py`), `speakers/inventory.py`, and `hub_mcp/toolsets/support.py`. Moving these
needs its own inventory and milestones. **Before** the broker's `ha.*` ops are forwarded to a
bridge, `ha.call` must check target entities, not just domain and service.

## 11. Memory

Budgets are per site in `site.toml` `memory_budget`: **Sun Peaks 3072 MB, Mercer Island
2048 MB** (v2 assumed 2 GB at Sun Peaks). Sun Peaks apps already sit near their budget (about
3.1 GB of app limits on 2026-12-05), so each milestone re-measures both sites before and after.
New always-on memory:

| Item | Estimate |
|---|---|
| `bdh-bridge-esphome` (headless) | 64–96 MB |
| `bdh-bridge-ha` per instance (headless) | 64–96 MB |
| Appliances app (Django) | 128–160 MB |
| Petkit `on_demand` → `always` (MI only today) | +128 MB while it would have slept |

Roughly 400–500 MB at full build-out. Each milestone measures before/after; if the budget
doesn't fit, the options are a smaller headless runtime, keeping the appliance view in the hub,
or asking Stefan about VM RAM.

## 12. Appliance lifecycle and bindings

### 12.1 Today

- Only the hub creates appliances (Settings → Connectors); `appliances.report` is filtered by
  install (`broker/rpc.py`).
- `Appliance.install` is a foreign key with `on_delete=CASCADE`: uninstalling a connector
  deletes the appliance, its mapping, values and incidents.
- `bdh_history` rows are keyed by the `appliance_key` string and survive as orphans; a new
  appliance reusing the key silently joins the old series.

### 12.2 New model

- **Immediately (before anything else), shipped:** `Appliance.install` is `PROTECT`, so no
  implicit delete (a reinstall, a raw row delete) can wipe an appliance. Removing an appliance
  and uninstalling its connector both go through `appliances.remove`, which deletes the
  appliance, its mapping, ESPHome key, readings, incidents **and its history**, in one step
  (the uninstall page names the appliances that go). If the history database can't be
  cleared, nothing is deleted. Keeping appliances unbound comes with bindings, below.
- **`Binding(appliance, install, contract, sources, since, until, approved_by)`**; at most one
  active. Additive migration: keep `install`, write both for one stable release, then drop the
  column (so an image rollback still works).
- **Uninstall** ends bindings; appliances become **unbound**: verdict `unknown`, headline "No
  connector", history and mapping kept. **Unbound appliances never create deliveries**, only one
  admin note.
- **Automatic rebind only for the same catalog app id and publisher** (a reinstall or update of
  the same app). Anything else, including a different connector serving the same contract, is
  **admin-approved rebinding** in Settings → Connectors with a diff (connector, publisher,
  sources, mapping).
- **Keys** are hub-assigned and unique per hub. Self-sourced connectors propose appliances
  through a new `appliances.register` op; the hub creates them unapproved, visible to admin,
  and refuses any key colliding with an existing appliance, bound or not.
- **A new connector doesn't see history from before its binding** unless admin grant it.
- **History series** stay keyed as today (`appliance_key, sensor, kind, unit,
  mapping_version`); the binding is recorded as time intervals on the appliance, not in series
  identity, so rebinding doesn't fork series.
- **Delete appliance** is explicit (hold to confirm) and removes its history.

### 12.3 As built (milestone 2)

- `appliances.Binding` (`appliances/models.py`) records each interval: `app_id`, the
  `publisher` the hub verified, the image, contract, sources, the mapping spec digest, `since`,
  `until`, why it ended and who approved it. A partial unique index allows one active binding
  per appliance; the install foreign key is `SET_NULL`, so ended bindings outlive the install.
- `appliances/bindings.py` is the only code that asks "which connector reads this appliance"
  (`active`, `connector_of`, `bound_to`, `ACTIVE`). `appliances/tests/test_bindings_guard.py`
  fails on any other Python or template that reads the old column or relation.
- The old `install_id` column stays as a shadow (`Appliance.legacy_install`, nullable) written by
  `bindings` only, so the previous image still runs on this schema. `manage.py
  appliance_bindings --check` / `--reconcile` repair rows the previous image wrote. A later
  release drops the column.
- Every write from a connector, the source worker, heartbeats and backfills carries a ticket
  (appliance, binding, mapping version) and is dropped once the ticket is stale. History is
  buffered only after the hub's transaction commits. Locks are taken in one order: lease,
  fence, `rules._lock`, then rows (install, appliances, binding, mapping, incident, delivery).
- Uninstall offers Keep (default) or Remove for the connector's appliances; the form carries a
  token of what it listed and a changed list is refused. Kept appliances show "No connector",
  open nothing and send nothing; the weekly summary has one line each.
- A reinstall or update of the same app id from the same verified publisher (the catalog repo's account,
  checked against the image the manifest was verified on) reconnects; a publisher change ends
  the bindings before the new image is asked for. Anything else is Settings → Connectors →
  Connect, which shows the comparison and refuses a page that is out of date.
- Outbox pushes are claimed (`sending`, with an expiry) before the send and rechecked at claim:
  a hub that dies mid-send may send a duplicate, never a push for an appliance with no connector.
- Each install gets a fresh random credential generation, never one used before by that app id.
- Seams for later milestones: `appliances.register` (5) creates through `bindings.check_key`
  and `create_appliance`; the history grant for a new connector (3) goes on `Binding`.

## 13. Changes to appliances-design.md (v3)

| v3 section | Change |
|---|---|
| §3 Connector, Appliance | Connector is a capability; an appliance belongs to the hub and has a binding (§3, §12). |
| §5 diagram, "The hub is the only path to HA" | The hub is the only path to any appliance source; ESPHome and HA appliance sources are bridges (§10). |
| §5.1 "The hub owns the device connection" | The hub owns mapping, policy and failover; the bridge owns the connection (§10.2–10.4). |
| §5.2 "Writes still go through the hub" | Kept for hybrid bindings (Arctic). Self-sourced bindings use `execute` (§5.4). The never-writes test stays for connectors without `execute`. |
| §9.2 intents | Manual commands become expiring `admin`/`guest` intents (§5.1). |
| §9.3 reconciler | Rate limits per contract and principal class; external-change classification is shared with §5.5; `accepted` returned before verification. |
| §10.2 grants | Adds `appliances.control`, contract names and principal tickets (§5.2, §7.1). |
| §11 Appliances page | Moves into the built-in Appliances app, last (§7.3). |
| §12/§13.3 "MI out of scope" | Still true for the appliances slice. Gemstone/petkit milestones run where those apps are installed (petkit on MI). |

## 14. Milestones (in value order)

1. **`PROTECT` on `Appliance.install`, full removal** (shipped; §12.2).
2. **Bindings:** additive `Binding`, unbound state, admin rebinding, explicit delete
   (§12.3). Release A (this one) writes the binding and the old column, so milestone 1 is still a
   rollback target. Release B, after A is stable at both sites, stops writing the column and
   clears it (milestone 1 is no longer a rollback target). Release C, after B has soaked at Sun
   Peaks, drops it.
3. **Control for Rheem** (with v3 Beta 2): command pipeline over a **transport interface**
   with an in-hub adapter (so bridge dispatch isn't written twice), principal tickets, consumer
   broker ops and grants, per-contract rate limits, external-change classification.
4. **Egress report** (gateway-only; can ship any time): authenticated rollups, eTLD+1
   baseline, SNI, DNS blocking test, OSV/`pip-audit` in the app template, promotion diff.
   *Planning (2026-12-05), in parallel with 2.*
5. **SDK model + gemstone/petkit** (one SDK release, one runtime pin bump): capabilities,
   `register`, `execute`, contract registry and extensions, `lights/1`, `pet_feeder/1`, the
   template and fake client.
6. **Scoped LAN egress** with mapping-derived grants and gateway restart handling.
7. **ESPHome bridge** (stream channel, start/restart, `source_owner` handover), then **HA bridge**
   for appliance fallback.
8. **Appliances app** (§7.3), after a memory check.
9. Later: `ha.call` target checks, then the rest of HA (§10.5); trust tiers and allowlists;
   split deployment.

## 15. Open questions

Decided by Stefan (2026-12-05):
- **Control starts with Rheem.** Arctic gets a firmware write path later; until then the
  `arctic` connector stays read-only.
- **A fake Rheem device is required** for milestone 3: an ESPHome-protocol simulator, so CI
  control tests never touch the real Sun Peaks water heater.

Still open for Stefan:
- **`ha.call` target checks** (§14 item 9) are a real gap today: an app with `ha.call:<domain.service>`
  can target any entity. Pull this forward as a small standalone hub fix?

Design:
- Are the `lights/1` and `pet_feeder/1` base types small enough, and what goes in extensions?
- Should the Appliances app stay an app if the memory budget is tight (§7.3, §11)?
- Is `accepted`-then-pushed verification enough for the UI, or do some controls (feed now)
  want a blocking wait with a timeout?
- Is the egress baseline shared only between our two sites, or per publisher once there are
  third-party apps?

## 16. Review summary (v1 → v2)

Three reviews of v1 (claude-opus-5.5): security (13 findings), architecture (15), operations/DX
(11). Main changes:

- **Identity:** app-signed identity is forgeable; added hub-signed principal tickets and a
  restricted background policy (§5.2).
- **Rebinding:** automatic rebind by key was a hijack path; now same app id/publisher only,
  hub-assigned keys, admin-approved otherwise, no pre-binding history by default (§12).
- **Enforcement honesty:** self-sourced readback is connector-attested; external-change
  detection only catches other actors (§5.5).
- **Alert fatigue:** external changes are recorded, not alerted, by default; egress compares by
  registrable domain with a cross-site baseline and a promotion gate (§5.5, §8.2).
- **Composition with v3:** manual commands are expiring intents; external changes follow v3's
  local-override rule (§5.1, §5.5).
- **Bridges:** scope narrowed to appliance sources (G3, §10.5); streaming channel, restart
  recovery, `source_owner` handover with rollback, per-instance HA bridges, non-admin HA user,
  HTTPS, `ha.call` target checks first (§10).
- **Data safety:** `PROTECT` now; additive binding migration; series identity unchanged
  (§12).
- **Scope cuts:** split deployment and trust tiers deferred; control first-party only (§6.4,
  §9).
- **Egress:** authenticated gateway channel, SNI, DNS test made blocking, prompt-injection
  hygiene for the Inspector, explicit list of what the report can't see (§8).
- **Extensions:** hub-owned registry, namespace ownership, inherited sensitivity, dynamic
  descriptors, versioning (§6.3).
- **Ops:** memory table (§11), mapping-derived LAN grants, gateway restart grace, correlation ids,
  milestones reordered by value with hidden dependencies made explicit (§14).
- **Kept against reviewer advice:** the Appliances app stays an app (Stefan's decision), shipped
  last with a memory check (§7.3).
