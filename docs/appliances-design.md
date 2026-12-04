# BDH appliances: connectors, health and history — design v3

Status: draft (v3, 2026-12-01). v2 followed a rubber-duck review by gpt-6.2-sol; v3 settles the
open questions (direct ESPHome source, incident grouping, % hot water) and adds calm
maintenance handling with how-to QR links. Not yet implemented.
Author: Stefan.
Repos: bdh-sdk, BlackDiamondHub (hub/broker), bdh-app-catalog, bdh-app-stays,
bdh-app-vacation-mode, new `bdh-connector-rheem-hpwh`, `bdh-connector-arctic` and
`bdh-connector-hbx-eco` (§5.2–5.4).
See also [apps-and-connectors-design.md](apps-and-connectors-design.md): connectors as an app
capability, control, bridges, bindings and egress. It supersedes the parts of this document
listed in its §13.

## 1. Why

Home Assistant integrations expose appliance data and stop there. The Sun Peaks water heater
shows the problem:

- Its ESPHome board reports about 40 values: tank temperatures, compressor, element, power,
  evaporator temperature, alarm codes and alarm history.
- On Nov 28 and 29 it logged two `T132 Water Heater difficulty satisfying demand` alarms, and it
  still shows an active `S131 Clean Filter Reminder`.
- HA showed every one of those values and never said anything.
- To answer "is something wrong?" you'd need to know Rheem's alarm codes, that S131 is a timer
  and not a sensor, and how a heat pump tank should behave. Then you'd write the automations
  yourself. Almost nobody does.

BDH should do that work. Pull the data, make sense of it, and tell people one of three things:
"all good", "keep an eye on this", or "this needs attention, here is what to do". Ideally it
tells them before something fails, the way a Bambu printer asks for grease when its motor
current drifts up.

## 2. Goals / non-goals

Goals
- **G1 Verdicts, not dashboards.** Every appliance has a health verdict in plain English. The
  raw sensors are one tap away.
- **G2 Knowledge ships with the connector.** Alarm codes, normal ranges, maintenance and failure
  signatures come in the box.
- **G3 Context-aware.** Occupancy, stays and the hub's own actions decide whether a reading is a
  problem.
- **G4 Early warning.** Validated per-appliance baselines catch wear before alarms.
- **G5 Acts, carefully.** Connectors can hold an appliance in a planned mode (vacation, preheat,
  High Demand for a full house). Every action is verified, and BDH never fights a person.
- **G6 Loose coupling.** Connectors never depend on each other. Data is shared by appliance
  type, read through the hub, behind grants.
- **G7 Our own history**, at the resolution and retention we choose.
- **G8 Honest about uncertainty.** Stale, missing or unverified data is reported as "unknown",
  never as "good".

Non-goals (for now)
- Replacing Home Assistant. HA stays in place for everything else; for devices with a local API
  (ESPHome) the hub reads them directly and falls back to HA (§5.1).
- A general automation engine.
- Letting the AI notify or control anything (§8.4).
- Cloud or remote access.

## 3. Terms

| Term | Meaning |
|---|---|
| **Connector** | An installable package (a BDH app of `kind="connector"`) that knows a vendor or model family: how to read it, how to control it, and what its data means. One connector can serve many appliances. |
| **Appliance** | One physical thing (water heater, freezer, generator, heat pump, valve). Belongs to exactly one connector. |
| **Plant** | A hub-owned grouping of appliances that work as one system (two heat pumps, their staging controller and the buffer tank). Cross-appliance signals and the Inspector read across it (§5.3). |
| **Appliance type** | A versioned SDK schema (`water_heater/1`, …) listing standard sensors and controls, so other code can use any water heater without knowing the vendor. |
| **Mapping** | The hub-owned, admin-approved binding from an appliance to exact HA entities and/or ESPHome native-API entities (§5.1, §10.1). It is the authorization boundary. |
| **Sensor / control** | A typed value or typed action with a stable id within the appliance. |
| **Signal** | A finding a connector raises from its own logic (a decoded alarm code, `cop_drift`). |
| **Incident** | A hub-owned problem with a lifecycle (§8.2), raised by a rule or signal. Deliveries (screen, phone) are tracked separately. |
| **Verdict** | `good`, `check`, `problem` or `unknown`, plus a headline and explanation. |
| **Plan** | The hub-owned occupancy and booking timeline: away, preparing from T, home from arrival to checkout (§9.1). |
| **Intent** | "Control C should be V from S until T, because R", derived from the plan, a person or a safety rule (§9). |
| **Knowledge pack** | Markdown and data in the connector: alarm catalogue, normal ranges, maintenance intervals, verified mode mappings and reverts, failure signatures. |

## 4. Use cases

How the pieces work together in practice. The first beta (§12) covers UC1 and UC5 read-only.
UC2 needs the control milestone and UC6 needs baselines. The rest show the design holds up beyond
one water heater.

### UC1 Long showers, or a failing heater? (real data, Nov 27–29)

What happened (hourly figures from HA history, so rough):
- Every 2–3 hours in the afternoons and evenings, 3–4.5 kWh of heat left the tank within an
  hour, and the lower tank fell to 14 °C.
- The compressor ran about 13 h each day.
- In hours between draws, the two-probe tank estimate rose 1.3–1.6 kWh against 400–450 W input.
  That's an apparent COP of about 3. It's not a measured COP (see §8.3).
- The evaporator ran 10–13 °C below room air.
- Twice the upper tank fell to 38–40 °C. Each time the upper element ran at about 5.4 kW and
  brought it to 54 °C in about 20 min, and the unit logged T132.

How BDH handles it:
1. T132 decodes as a *warning*: "couldn't keep up, element took over".
2. The daily job derives the draws (count, size) and the element's response (power jump,
   upper-tank rise). Deterministic checks pass: the element answered at full power, and the
   compressor drew normal power with a normal evaporator gap.
3. Verdict: **good**, "Hot water ran short twice because of heavy use. The heater is working
   normally." There's no phone push.

How the alternatives would look:

| Signature | Heavy usage | Weak heat pump | Broken element |
|---|---|---|---|
| Tank energy proxy | Steep drops (draws) | Slow rise in compressor-only, no-draw windows | Upper tank flat while the element is "on" |
| Recovery COP (§8.3) | Normal | Below baseline in the same room-temperature bin | — |
| Evaporator gap | Normal | Narrows (refrigerant) or widens (airflow) | — |
| Power with the element on | ≈5.4 kW | — | Stays at heat-pump level |

The element check is deterministic and works from day one. The heat-pump column needs a
validated baseline.

### UC2 Get ready for guests (control milestone)

1. A stay with 8 guests is booked for Friday 16:00. The plan says away until then.
2. The plan produces timed intents for the water heater:
   - `off`, reason "away", until the preheat start;
   - `eco`, from the preheat start;
   - `high_demand`, from arrival to checkout (reason "stay:<id>, 8 guests"), because the
     booking is large.
3. The preheat start comes from learned **time to usable hot water**. That's measured on this
   unit as cold start → upper tank ≥ 49 °C and hot-water ≥ 80%, binned by room temperature,
   with a margin.
   - The physics floor: 303 L × 28 K ≈ 9.9 kWh thermal, about 7 h at 1.4 kW thermal.
   - Until enough cold starts are measured, it uses that floor plus 50%.
4. Before each change the hub checks the readings are fresh. It sends the command, then waits
   for **readback** (the device reports the new mode). An accepted HA service call alone isn't
   success.
5. **Readiness check:** at T−2 h it requires upper tank ≥ 49 °C. If not, the admin gets a
   *problem* push: "Water heater is behind for Friday's guests." Switching to electric is an
   offered action, not automatic, until verified on this unit.
6. The device drops High Demand after 24 h. A verified revert (§9.3) is re-applied; a person's
   change isn't.
7. If the booking is edited or cancelled, the plan recomputes and superseded intents are dropped
   before anything is sent.

### UC3 Several appliances drop out at once

1. At 02:10 the water heater, freezer and heat pumps stop reporting within a minute.
2. The hub groups the incidents and looks at what they share.
   - If they all come through the same HA instance and HA itself is unreachable: "Lost contact
     with Home Assistant."
   - With independent evidence of utility loss (the Generac connector reports "utility lost /
     generator running" via the optional `appliances.read:generator`): "Power is out; the
     generator is running."
   - Otherwise: "Several appliances stopped reporting at once; cause unknown."
3. When they come back, each appliance is checked on its own: back in its intended mode, alarms,
   sensible readings.
4. The freezer reports what it can prove. If its own logger covered the gap, "Freezer peaked at
   −9 °C during the outage" (with the pack's food-safety threshold). If not, "No freezer data
   from 02:10 to 05:40; check the freezer." Never "food is fine" without data.

### UC4 Freeze watch while away

1. It's −28 °C outside and the lodge is away.
2. The heat-pump connector decodes HP1 in fault and HP2 at maximum.
3. The mechanical-room temperature (a named, freshness-checked context input) is falling
   0.6 °C/h, sustained over 2 h.
4. The hub projects a conservative time-to-8 °C range and raises a **problem** while there is
   time to act: "HP1 stopped (fault <code>: <meaning>). HP2 can't hold the house. The
   mechanical room could reach 8 °C between 5 and 7 am."
5. A deterministic **critical** at 8 °C stays as the fallback whatever the projection says.
6. A stale room sensor makes the verdict `unknown` and raises a check-level incident of its own.

### UC5 The valve is closed

The shutoff valve tests context. The cause comes from linked events, never from the valve state
alone.
- **Closed by a confirmed leak response** (leak event → hub or HA valve command → closed
  readback): a *problem*, "Water shut off at 03:12 because the mechanical-room leak sensor got
  wet. Check for a leak."
  - Reopening is blocked while the leak sensor is wet or stale.
  - The water heater's state is reported from its own data, not assumed safe.
- **Closed with no linked leak event:** a *check*, "The main water valve was closed at 14:05.
  Was this intentional?" with the admin action **Yes, leave it**.
- **Closed and guests arrive within 24 h:** a *problem*.

### UC6 Wear before failure (baseline milestone)

1. Over six weeks, recovery COP (§8.3) in the 18–20 °C room bin drifts from 3.1 to 2.5 across
   ≥10 comparable windows. Element share rises from 3% to 12%.
2. The maintenance log shows the filter cleaned 9 weeks ago.
3. Verdict: **check**, "The heat pump is losing efficiency, probably airflow. Clean the filter;
   if it doesn't recover in 2 weeks, have it serviced." One phone push on the change, then quiet.
4. The baseline from before the cleaning is frozen. After the next cleaning, the new windows are
   compared to it, and the result is either "recovered" or "filter wasn't the cause".

### UC7 A guest asks why the water is cold

1. The assistant's guest-safe `appliance_status` returns the guest projection: "Hot water is at
   35% and recovering after heavy use, about 40 minutes to full." No codes or maintenance.
2. A later milestone may add an admin-enabled guest **boost**, enforced server-side:
   - only during an active stay;
   - a cooldown;
   - it expires by checkout at the latest;
   - admin and safety intents still win.

   Guest writes are not in the betas.

## 5. Architecture

```
         HA (fallback, cloud integrations)         direct device APIs (ESPHome native API)
                 │  mapped reads/writes only                   │
                 ▼                                             ▼
   ┌──────────── hub: HA access via mapping (§10.1), freshness, command dispatch ─────────────┐
   └───────┬──────────────────────────────────────────────▲───────────────────────────────────┘
           │ snapshot + changes + heartbeats               │ typed control requests (hub-initiated)
           ▼                                               │
   ┌──────────── connector (BDH app, kind=connector, own container) ──────────────────────────┐
   │ decode → appliance model → signals, daily features, knowledge pack, control translation  │
   └───────────────────────────────┬──────────────────────────────────────────────────────────┘
                                   │ broker: appliances.report / event / signal / features
                                   ▼
   ┌──────────────────────────── hub ──────────────────────────────────────────────────────────┐
   │ registry · mappings · rules · incidents + delivery outbox · plan + intents + reconciler  │
   │ verdicts · AI review (advisory) · baselines · history service → bdh_history DB           │
   └──────┬──────────────────────┬───────────────────────────┬──────────────────────────────────┘
          ▼                      ▼                           ▼
   other apps (grants)     screens & phones          voice/chat assistant
```

- **Connectors are apps.** They reuse the catalog, betas, containers, secrets, settings, health
  and the broker. `kind="connector"` lists them under *Settings → Connectors*.
- **The hub is the only path to HA for mapped appliances.** It owns the mapping, freshness and
  command dispatch. Connectors translate ("high_demand" → `select.select_option` on the mapped
  entity) and interpret, but they hold no generic `ha.call`.
- **The hub owns shared state:** registry, incidents, plan, intents, verdicts, history. A
  connector can crash or be removed without losing any of it.
- **Connectors never call each other.**

### 5.1 Sources: direct ESPHome first, HA as fallback

Verified 2026-12-01: the Sun Peaks board (`econet-hpwh`, 192.168.10.28, ESPHome 2025.7.4,
esphome-econet v3.0.2) answers the ESPHome native API on TCP 6053. A second client connected
from builder.mi alongside HA and got 42 entities, 6 services and 38 states within 5 s. The web
server (port 80) is off.

- **The hub owns the device connection**, not the connector. A mapping can bind a role to a
  native-API entity (by ESPHome object id) as well as to an HA entity; the same enforcement,
  freshness and command dispatch apply to both.
- **Primary = direct, fallback = HA.** Reads come from the native API while it's connected. If it
  drops for more than 60 s, the hub switches the mapping's reads to the HA entities and marks the
  source on every observation (`obs.source = esphome | ha`). Commands always go to one path per
  appliance at a time, with readback on whichever source is live; a command is never sent on
  both.
- **Why direct:** sub-second updates, no dependency on HA restarts or upgrades (the EcoNet cloud
  integration has already broken on an HA upgrade), and every value the firmware publishes rather
  than what an integration chose to expose.
- **Encryption is supported but optional.** The board has no API encryption key today. That's
  acceptable for now: it sits on the BDL LAN, which guests can't reach (the guest network is
  isolated; only the lodge's own devices are on it). Moving it to an encrypted API is planned but not
  required to start.
  - The connection settings have an **API encryption key** field (a secret, empty = plaintext),
    present from Beta 1. Adding a key later means reflashing the board with `api: encryption:
    key:` and updating HA's ESPHome entry with the same key; no code change.
  - The settings page shows "Not encrypted" next to an empty key so it isn't forgotten.
- ESPHome supports several API clients at once, so HA keeps working unchanged.

### 5.2 Sources: vendor APIs the hub doesn't speak

Some devices have a better local API than HA exposes, but it is vendor-specific (the Arctic
Controller's integration WebSocket, §5.4). Teaching the hub every vendor protocol doesn't scale,
so for these the **connector holds the read connection**:

- **Reads:** the connector connects directly, decodes, and reports with `obs.source = <vendor>`
  (e.g. `arctic`). Credentials are connector secrets, never logged.
- **Fallback:** if the direct link is down for more than 60 s, or the credential is rejected,
  the connector reports from the mapped HA entities instead (read through the hub as in §5.1),
  and raises a `source_degraded` signal so it isn't silent.
- **Writes still go through the hub.** The connector never sends a control command on its
  vendor connection, even if the credential would allow it. Control intents (§9) go out through
  the hub over the mapped HA entities, with the hub's usual enforcement and readback. A vendor
  write path is only added if the hub can enforce it (a scoped credential the connector can't
  use for writes, or the hub speaking the protocol itself).
- **Code review gate:** vendor-API connectors are first-party, and a test asserts they never
  call a write endpoint.

### 5.3 Plants

Some appliances only make sense together. At Sun Peaks, the ECO-0600 decides when each heat
pump runs, both heat pumps feed one 160 gal buffer tank, and the Thermux sensors measure the
loop they share.

- A **plant** is a hub-owned grouping (admin-defined, like a mapping): a name, its member
  appliances, and optional plant-level sensors (the buffer tank temperature).
- Members stay separate appliances with their own verdicts, so one unit failing doesn't mark
  the other down. The plant has its own verdict, which is the worst of what it can still
  deliver ("heating OK on one unit").
- **Plant signals** compare members: lead/lag run-hour balance, one unit's COP lagging its twin
  at the same outdoor temperature, both units short-cycling because the staging controller
  calls too often.
- Members can come from different connectors (`arctic` and `hbx_eco`). Connectors still never
  call each other; the hub evaluates plant rules over their reports, and the Inspector reads
  across the plant (§8.6).

### 5.4 Arctic heat pumps and the HBX ECO-0600

**Equipment (Sun Peaks):** two Arctic 060ZA/BE inverter heat pumps (HP1 192.168.10.199, HP2
192.168.10.19), each run by our own Arctic Controller (`sslivins/arctic-controller`), on a
shared 160 gal (606 L) buffer tank with about 30 % propylene glycol. An HBX ECO-0600 (AECO-1988)
stages them. Thermux BACnet sensors measure each unit's supply and the shared return.

**`bdh-connector-arctic`** (headless, one install for both units):

- **Settings:** a list of controllers, each with address, integration token and certificate
  fingerprint (secrets). Each controller is its own appliance (`hp1`, `hp2`) with its own
  online state, freshness, faults, verdict and history; one being unreachable never affects the
  other.
- **Source:** the controller's integration WebSocket (`/api/v1/events`, TLS on 8443, pinned
  self-signed certificate). It's a plain WebSocket with JSON messages: `hello`, a full state
  snapshot on every change and periodically, ping/pong. The controller accepts three
  integration clients, so HA and the connector fit side by side. Fallback: the hass-macon
  entities in HA (§5.2).
- **Credential, interim:** the controller has one integration-token slot, and re-pairing
  rotates it. Until the firmware supports more, the connector reuses HA's token and pinned
  fingerprint, copied from the hass-macon config entry. If HA is re-paired, the connector gets
  a 401, falls back to HA and raises "credential rotated".
- **Credential, end state:** firmware supports several named pairings ("Home Assistant", "BDH
  hub"), each with its own token, revocable on its own and listed on the controller's screen,
  ideally with a read-only scope so §5.2's write rule is enforced by the device. Tracked in
  arctic-controller.
- **Events and backfill** come from the controller's REST API with its X-API-Key, polled
  slowly (every few minutes for `/api/events`), never for live values. The controller keeps
  about 14 days of 30 s telemetry, its event log and an energy ledger; the connector backfills
  those once (`/api/heatpump/temperature-history`, `/api/energy/daily`, `/api/energy/runs`,
  `/api/events`), and HA long-term statistics cover the time before.

**`heat_pump/1`** (new SDK type):

| Sensor | Kind | Notes |
|---|---|---|
| `online` | bool | required |
| `working_mode` | str | required: `cooling`, `floor_heating`, `hot_water`, `auto`, `freeze_protection`, … |
| `operation` | str | required: `heating`, `cooling`, `defrost`, `freeze_protection`, `idle`; uses the live direction, not the stale mode register |
| `compressor_on`, `compressor_hz` | bool, num | |
| `supply_temp`, `return_temp`, `delta_t` | num °C | from the external sensors when configured |
| `inlet_temp`, `outlet_temp`, `tank_temp`, `outdoor_temp` | num °C | the unit's own probes (whole degrees) |
| `setpoint` | num °C | the active setpoint |
| `power_w`, `heat_out_w`, `cop`, `cop_source` | num, num, num, str | `cop_source` says whether COP came from external sensors or the unit |
| `flow_lpm`, `fan_rpm`, `eev_steps` | num | |
| `defrost_on` | bool | |
| `fault_codes` | list | |

Identity: brand Arctic, model 060ZA/BE, controller firmware version, controller device id.

**Events:** compressor start / stop, defrost start / end, fault raised / cleared, working-mode
change, freeze-protection run.

**Signals and knowledge pack:**
- From the start: active fault (with Arctic's troubleshooting link per code), offline, starts
  per hour above the pack's limit (short-cycling), defrost much more often than the outdoor
  conditions explain, freeze-protection runs getting more frequent.
- Baseline milestone: COP against the published 060 curves at the same outdoor and supply
  temperature, and against the twin unit (a plant signal).

**`bdh-connector-hbx-eco`** (separate connector): the ECO-0600 is a different vendor, reached
through HBX's cloud with its own credentials, so it fails independently of the controllers and
can be reused on sites with other heat pumps. It reports the call for heat and per-stage
demand, lead/lag and rotation, stage run hours, and the precise buffer tank temperature
(0.1 °F; the Arctic units' own tank probe reads about 3 K high). Its tank temperature is the
plant-level sensor. Whether its local TCP 2000 interface can serve reads without the cloud is
to be checked.

## 6. SDK surface (sketch)

```python
from bdh_sdk import appliances as ap

spec = PluginSpec(
    id="rheem_hpwh", kind="connector",
    permissions=["appliances.report"],
    appliance_types=["water_heater/1"],
    mapping=ap.Mapping(                      # what the admin's picker must bind (§10.1)
        integration="esphome", device_model="econet",
        roles={"upper_tank_temp": "sensor", "mode_select": "select", "climate": "climate",
               "alarm_reset": "button", "compressor": "binary_sensor", ...}),
    appliances=list_appliances,              # () -> [ap.Appliance]
    translate=translate_control,             # (appliance, control, value) -> [ap.HACommand]
    decode=decode_state,                     # (appliance, mapped states) -> values, events, signals
    knowledge="knowledge/",
)

ap.report("hpwh", {"upper_tank_temp": 40.6}, observed_at=ts)  # source timestamps, not arrival
ap.event("hpwh", "alarm", code="T132", raw="...")
ap.signal("hpwh", "element_no_power", severity=ap.PROBLEM, facts={...})
ap.features("hpwh", day, {...}, provenance="live|backfill")
ap.history("hpwh", "upper_tank_temp", since, until, step="15m")
ap.context()   # plan (away / preparing from / stay window, guest count), outdoor temp
```

- **Types** list required and optional sensors (`water_heater/1` requires `online`, `mode`,
  `hot_water_pct` and a tank temperature). Generic rules and UI work for any connector that fills
  the required set.
- **The connector doesn't call the HA control path directly.** The hub calls `translate` when an
  intent needs applying, checks the commands only target mapped entities, sends them, and
  verifies readback.
- **`appliances.report` covers only appliances registered by the same install.** It can't touch
  others, set intents or claim a priority.
- **Existing occupancy hooks stay** for apps that aren't connectors. Connectors get the plan
  through context and intents instead (§9.1).

## 7. History

### 7.1 Store

- A separate database `bdh_history` on the site's Postgres (BDL: postgresql.bdl), with its own
  role. Only the hub has credentials (`HISTORY_DB_NAME`, `HISTORY_DB_USER`, `HISTORY_DB_PASSWORD`,
  `HISTORY_DB_HOST`; unset = history off).
- It's migrated by the hub's entrypoint (`migrate --database history`) with a database router
  (`appliance_history.router`). A failed history migrate only logs; the hub still starts.
- **Live health and control never depend on it.** Current values, freshness and intents live in
  the hub. If the history DB is down, the hub keeps buffering in memory (up to 200k rows, oldest
  dropped first) and after 5 minutes raises one hub-level check incident ("Not recording
  appliance history since HH:MM"), shown as a banner on the Appliances page. Appliance verdicts
  are unaffected.
- *As built:* `obs` is a plain table with batched deletes rather than daily partitions; at
  ≈260k rows per series per 90 days that's cheap, and partitions can come later if needed.
  Unchanged values are written only as 5-minute heartbeats; a value holds for at most 15 minutes
  in the aggregates, so a silent source shows up as a gap.

| Table | Content | Retention |
|---|---|---|
| `series` | (appliance key, sensor id, kind, unit, mapping version) → id | forever |
| `obs` | source observations as received: series, observed_at, value, provenance | 90 days, daily partitions; deletion runs after the rollup watermark passes and cuts at exactly 90 days |
| `agg_1m`, `agg_15m` | time-weighted mean, min, max, last, coverage (seconds of known value), gap flag | 1m: 90 days. 15m: forever |
| `events` | mode changes, alarms, element on/off, draws, valve moves, commands (requested / accepted / observed, with intent id and reason) | forever |
| `features_daily` | named values plus covariates, provenance, and the ids of the windows they came from | forever |

- **"Raw" means source observations** (state changes plus heartbeats), kept 90 days. Aggregates
  are time-weighted, so change-only data doesn't bias means.
- **Late and duplicate data:** rows are keyed by (series, observed_at), so a duplicate is
  ignored. A late row re-opens its 1m and 15m buckets until the watermark (2 h) has passed.
- **Backfill:**
  - HA's recorder (about 10 days of state changes) becomes `obs` with `provenance=backfill`.
  - HA long-term statistics (hourly mean, min, max) become `agg_15m`-compatible hourly rows
    marked low-resolution.
  - Features that need sub-hour timing (draws, element runs, recovery windows) are computed only
    where `obs` exists.
  - *As built:* `manage.py appliance_backfill <key> [--days 30] [--no-stats]`
    (`appliances/backfill.py`). The recorder is replayed through the connector like live HA
    readings (own replay key, so the live connector state is untouched), up to the first live
    observation, with heartbeats for held values; 1m/15m are rebuilt over that range. Statistics
    fill the hours before the recorder starts, only for numeric sensors the connector shows to
    follow a single statistics role. Re-running adds nothing.
- **Load:**
  - About 20 numeric series per appliance. One series changing every 30 s is ≈260k `obs` rows
    per 90 days, and the per-series volume of the 1m aggregates is similar.
  - Ingest is batched (≤10 s or 500 rows). Backfill runs one appliance at a time with a row cap
    per transaction.
  - Queries need an explicit series and time range, capped at 31 days of `obs`.
  - The beta load test is backfill and live reporting at the same time.
- **Backups:** `series`, `events`, `features_daily` and `agg_15m` nightly; `obs` and `agg_1m`
  best-effort.
  - Restore is tested both ways: the history DB alone (hub keeps running; features rebuild from
    whatever `obs` and aggregates remain) and both databases together.
  - Appliance keys are stable ids from the hub registry, so the series stay linked after a
    restore.

## 8. Health

Detection happens in rules, signals and baselines. The AI only explains. The incident lifecycle
and every delivery belong to the hub.

### 8.1 Rules and verdicts

- **Freshness first.** Every mapped sensor has an expected cadence: its heartbeat, or HA's
  `last_reported`.
  - A required sensor that's stale or unavailable makes the verdict `unknown` and opens a
    *check* incident "No fresh readings since 14:05" (the time it was last current; with the date
    when that wasn't today), naming the silent sensors.
  - Stale data never counts as good and never authorizes a write.
- **Deterministic floor.** Alarm codes decode through the pack's catalogue:
  `{class: reminder | warning | fault, meaning, action, howto?}`.
  - A *reminder* (routine maintenance such as S131) never raises the verdict above *check* and
    is shown as maintenance, not as a problem (§8.5).
  - An active *fault* sets the verdict floor to *problem*.
  - An open incident from a rule sets the floor to its severity.
  - Nothing else (AI included) can lower the verdict below the floor.
- **Suppress only the expected condition.** If the plan put the heater in `off` for "away",
  then "mode is off" and "tank is cold" are expected. Readiness checks, faults, staleness and
  failed commands are *not* suppressed by occupancy.
- **Rules are declarative**, and thresholds come from the pack. The admin can tune them per
  appliance; each rule's text and actions come from the pack's reviewed catalogue.

```yaml
- id: not_ready_for_arrival
  when: plan.arrival_within(2h) and upper_tank_temp < 49
  fresh: [upper_tank_temp]
  severity: problem
  text: "Hot water isn't ready for guests arriving {arrival}."
  actions: [switch_to_electric]   # from the pack's allowlist; admin confirms
```

### 8.2 Incidents and deliveries

**Incidents**
- An incident has a key, severity and state: `open → acknowledged → resolved`, plus `snoozed`.
- Resolving has hysteresis. Raising the severity re-opens delivery.
- Acknowledging stops repeats but **doesn't resolve**. A hazard stays visible on the page and
  card until its condition clears, and it is re-notified if it worsens.

**Grouping** (keeps one problem from turning into a stream of alerts)
- **One open incident per appliance per condition family**: `offline`, `not_heating`,
  `vendor_alarm`, `maintenance`, `readiness`, … New symptoms in the same family attach to the
  open incident as evidence instead of opening new ones.
- **Root causes absorb their symptoms.** The pack declares precedence: `offline` hides every
  other family for that appliance; a vendor alarm (e.g. T132) hides the derived symptoms it
  explains ("tank cold", "element running a lot"). The hidden symptoms stay in the incident's
  timeline.
- **Shared causes across appliances.** When ≥2 appliances open `offline` within 2 min, the hub
  looks for a shared dependency it can prove: the same source (HA instance, ESPHome network
  segment), or a `generator` / utility signal (UC3). If it finds one it opens a single parent
  incident and links the children; otherwise the parent says "cause unknown". Explicit dependency
  modelling (switch, circuit) waits until we have a second appliance that needs it.
- **Phone pushes happen only on open, on a severity increase, or as a 24 h reminder** for an
  unacknowledged *problem*. Attaching evidence or a child only updates the card.
- **Closing needs 30 min clear** (per-family override in the pack), so a flapping sensor doesn't
  open and close incidents.

**Deliveries** are rows in a durable outbox, with one idempotency key per scheduled send:
`(incident, channel, sequence)`.
- They survive restarts and have bounded retries.
- "Delivered" means ntfy accepted it (HTTP 2xx), not "queued".
- The current phone sender's 6 h per-key dedupe is replaced, for incidents, by the outbox's own
  schedule. Plain app notifications keep the existing behaviour.

| Severity | Where it shows | Phone | Repeats until acknowledged |
|---|---|---|---|
| maintenance | page + card note (not a warning colour) | no; weekly summary only | none |
| check | page + card badge | once per incident | none (weekly summary lists it) |
| problem | page + screen alert when someone's home | yes | every 4 h |
| critical (freeze, leak) | everything, spoken, night window ignored | yes | every 30 min |

**Other routing rules**
- When away, alerts go to phone only.
- Guests see only the guest projection.
- The night window holds *check* and *problem* deliveries until morning, but never *critical*.
- **Weekly summary** push: "All 6 appliances good" or a short list. It also proves the delivery
  path works. A failed weekly delivery shows on the hub card.

### 8.3 Baselines

Only measurements whose physics hold up are used:

- **Tank energy proxy ("% hot water"):** heat stored is estimated from the upper and lower
  probes and shown to people as a **percentage** (0% = tank at inlet temperature, 100% = whole
  tank at setpoint). Never "showers left": usage varies too much per person to promise that.
  - Start: a weighted blend of the two probes, `E = m·c·(w·T_upper + (1−w)·T_lower − T_inlet)`,
    with `w` initially 0.5.
  - Calibrate `w` per unit against energy we *know* went in: element runs (≈5.4 kW, efficiency
    ≈1) and compressor-only, no-draw windows. Fit `w` so ΔE matches input; refit monthly.
  - No vendor curve is assumed (Rheem doesn't publish one).
  - The model's uncertainty is reported with the estimate (e.g. "about 60%").
  - Two probes can't give exact whole-tank energy, so baselines use it as a trend, not an
    absolute.
- **Recovery COP:** measured only in **qualifying windows**: compressor on, element off, no
  draw (proxy not falling), fresh data throughout, ≥30 min. It's computed as Δproxy ÷ the
  integrated electrical energy over the same window, binned by room temperature.
- **Element response:** the power step and upper-tank rise per element run. This is
  deterministic and doesn't need a baseline.
- **Drift needs all of these:**
  - ≥10 qualifying windows in the bin;
  - a change of at least 15% against the median of the previous 60 days;
  - sustained for ≥7 days;
  - and it raises a `baseline_drift` signal at *check* only.
- **Maintenance:** a logged maintenance freezes the pre-maintenance baseline for comparison
  (UC6).
- **Sanity check:** the Nov 27–29 hourly numbers give an apparent COP of about 3. That's
  plausible for a heat pump water heater in a 16–18 °C room, but it's from hourly net figures
  that include standby loss and any small draws, so it isn't a baseline.

### 8.4 AI review (advisory)

- **When:** daily per appliance, and after new signals. At most one review an hour per
  appliance.
- **Input:** a compact pre-digested summary:
  - type, model and knowledge pack excerpt;
  - the deterministic verdict floor and open incidents;
  - features vs baseline, recent events, the maintenance log and context.
- **Output:** strict JSON `{headline, explanation, guest_text?, suggested_actions[], cites[]}`.
  - Citations must match input facts.
  - Suggested actions must be ids from the pack's allowlist. They're rendered as buttons the
    admin presses, never run automatically.
- **What it doesn't do:** it sets no verdict, opens no incident, sends no notification and
  touches no devices.
  - It writes the *explanation* of a verdict the rules decided.
  - If its suggested tone conflicts with the floor ("everything's fine" with an open fault), the
    output is discarded and logged.
- **Scope:** this review only explains verdicts. Finding problems the rules don't know about is
  the Inspector's job (§8.6).
- **Tests:** recorded scenarios replay through it: Nov 27–29 must explain "heavy use", and
  synthetic element-failure and stale-sensor cases must not read as healthy.

### 8.5 Maintenance

**Routine maintenance is not an emergency.** The goal is that an admin who knows nothing about
heat pump water heaters reads it, isn't worried, and knows exactly what to do.
- **Tone:** maintenance items use their own `maintenance` severity: neutral colour, no alert
  sound, no phone push (the weekly summary mentions them), and wording that says the appliance is
  fine: "Routine maintenance: the air filter is due for a rinse. The heater is working normally."
  The verdict stays *good* unless there's evidence of an effect.
- **Escalate on evidence, not on time.** A reminder only becomes a *check* if data shows an effect
  (UC6: COP drifting with the filter overdue), and then the text says what changed.
- **Explain the code.** Each catalogue entry says what the code is and isn't ("S131 is a runtime
  timer, not a sensor; it appears every few months whether or not the filter is dirty").
- **How-to links with a QR code.** Each maintenance entry in the pack carries `howto`: a title,
  a short in-app step list, and a URL (the manufacturer's manual page or video). The card shows
  the steps and a QR code so the admin can open the guide on their phone at the appliance. Packs
  are reviewed; links are checked in CI (HTTP 200) and fall back to the in-app steps if dead.
- **First test case:** the Sun Peaks heater's active S131 is left in place on purpose. When the
  connector comes online it should show as a calm maintenance card with the filter how-to and QR.

```yaml
S131:
  class: reminder
  meaning: "Clean filter reminder (runtime timer)"
  verdict_text: "Routine maintenance: the air filter is due for a rinse. The heater is working normally."
  howto:
    title: "Clean the air filter"
    steps: ["Pull the filter out of the top of the unit", "Rinse with water, let it dry",
            "Slide it back in", "Tap 'I cleaned the filter' below"]
    url: "<Rheem ProTerra manual: filter cleaning>"
  clears_with: alarm_reset   # admin action, verified (below)
```

**Logging maintenance and resetting the device are separate actions.**
1. **I cleaned the filter** records the date in the maintenance log.
2. If the device's reminder is still active, the page offers **Clear the reminder on the
   heater**.
   - That's an admin action. It runs only after the pack confirms what the reset button clears
     on this model.
   - It's verified: alarm_1 must no longer show S131 and no other active alarm may disappear.
     Anything else is reported.

The pack defines the intervals. The hub's reminders come from the log, not the device timer.

### 8.6 The Inspector (admin-only health analyst)

The Inspector looks for degradation before something fails and, when it is sure, writes a
report a technician can act on. It is separate from the guest voice assistant and is
**admin-only**: its findings, reports and proposals never appear on guest screens, in guest
voice or in guest-facing fields.

**False positives are the main risk.** Silence must mean "assessed and healthy", not "no data".

#### Who does what
- **Code** extracts windows, computes features, checks confounders and proposes candidates.
  It does all arithmetic.
- **The AI** matches candidates to failure modes, reads free-text context (site facts,
  maintenance notes) and writes the report. It never "rules out" anything by itself: a
  confounder it couldn't check is *unknown*, never *ruled out*.
- **Verification** is code: the hub replays every query and program a finding cites before the
  finding is shown. There's no second model.

#### Signals (direct ones first, COP supporting)
- Water heater:
  - evaporator gap in steady compressor runs vs room and tank temperature (airflow, filter,
    refrigerant);
  - compressor power vs tank temperature;
  - tank energy lost while the lodge is empty and the heater is on (T&P drip, leaks), and
    standby loss rate;
  - element response (§8.3);
  - recovery COP as a regression on room temperature, starting lower-tank temperature and
    setpoint, tracking residuals.
- Windows with a source switch (ESPHome→HA), a mapping or firmware change, or gaps are excluded.
- Detectable early on the HPWH: airflow/filter, refrigerant loss, fan wear, leaks/T&P, element
  failure. Not detectable with these sensors: capacitor, control board, anode/tank corrosion,
  condensate clog. A failure-mode catalogue records this per mode.

#### Influences and site facts
- Each appliance has **influences**: things that drive it. For example, heat pump demand ←
  ECO-0600 call signal, outdoor temperature, thermostat setpoints. They can come from HA, any
  connector, or another appliance.
- Code normalises for influences first (e.g. degree-days, setpoint changes), so "the heat pumps
  ran 40% more because it was colder" never reaches the AI. The AI only looks at what's left.
- The AI may **propose** a new influence; the admin approves it. Approved influences are recorded
  into `bdh_history` like appliance values, so long baselines exist. Influence definitions are
  versioned, and a new one is checked against held-out periods and injected faults first, so
  normalising can't explain away the fault itself.
- **Site facts** are structured and dated (effective from/to), optionally linked to series. A
  fact without linked data can only raise questions, never rule something out. Suppressions are
  structured (appliance, condition, metric range, expiry); free text is a note only.

#### Data access (read)
- The Inspector can read nearly everything at the site (appliance history, HA entities,
  connector data, camera events, door and lock history) through **hub-owned, typed, read-only
  tools**. It never holds an HA or connector token, and no write tool exists. HA has no reliable
  read-only token scope, so the hub is the boundary; the hub may additionally use a separate HA
  user in the read-only group.
- **Reading is not sending.** A hub-enforced evidence projection filters everything before it
  goes to the model provider: appliance measurements and coarse occupancy by default; no
  credentials, door codes, guest identities or audio. Raw footage is exceptional and scoped to a
  camera, a time window and a purpose. Provider retention and training use must be settled
  before sensitive data is sent.
- **Prompt injection:** retrieved content (entity names, logs, notes, connector data, text in
  camera events) is evidence, never instructions. Tools are allowlisted and typed (no arbitrary
  HTTP, SQL, shell or HA service calls); the model can't choose destinations; report content is
  escaped and can't load external resources.
- Budgets limit queries, rows and runtime per run. Every query is logged.
- v1 starts from a fixed evidence bundle built by code plus a deterministic influence resolver
  (reproducible, CI-testable). Bounded follow-up read tools come once replays show it needs them.

#### Analysis sandbox
The model runs in the cloud and writes code; the code runs **on the hub**:
- an ephemeral container with no network, a read-only filesystem, non-root, no credentials,
  and CPU, memory, time and process limits; it writes only to its output directory;
- input is a hub-built data snapshot that has passed the evidence projection; there's no live
  tool access from inside;
- output is numbers, tables and chart specs (Vega-Lite) that the hub renders; no raw HTML;
- the code and the input snapshot's hash are stored with the finding, so the verifier can rerun
  them and every number is reproducible.

Bulk data never leaves the hub; only filtered results go back to the model.

#### Changing things (approval without fatigue)

| Tier | Examples | Approval |
|---|---|---|
| Investigation | queries, analysis, sandbox programs, drafting reports | never |
| Internal operations | rerunning analysis, refreshing telemetry within limits | automatic, logged |
| Standing policy | one reviewed low-risk action on named equipment under stated conditions | an admin approves the policy once; runs appear in a digest |
| Fix plan | change a setting, observe, conditionally restore | an admin approves the whole bounded plan once |
| Privilege or privacy change | wider sensitive access, raw footage, new report recipient, policy changes | always explicit |

- "Reversible" isn't "safe": comfort, sanitation, freeze protection and equipment cycling can
  suffer even if a setting is restored. v1 has **no** standing policies for physical changes.
- A standing policy names the device, operation, absolute and cumulative limits, frequency,
  duration, prerequisites, expiry and a kill switch. The hub, not the model, decides
  eligibility.
- A plan is immutable: steps, allowed branches, stop conditions, observation periods and the
  restore. Rechecking state needs no prompt; a different target, a larger change or an exceeded
  bound needs a new approval.
- **The hub executes, never the model.** An approval is bound to canonical typed fields (admin,
  site, stable device id, mapping version, operation, units, parameters, preconditions, expiry,
  nonce), rendered from those fields rather than the AI's prose, and consumed atomically. The
  hub rechecks state and authorisation at execution. A timeout means "outcome unknown", never a
  blind retry.
- Execution is a durable state machine with readback. Restores happen only if the device is
  still in the state the plan set (so a later manual change is never overwritten); device-native
  timed overrides are preferred. Failed or uncertain recovery escalates to the admin.
- **Admin proof:** `is_staff`, the synthetic admin of an admin stay and a kiosk session are
  **not** proof that a real admin approved. Each approval needs fresh admin proof: by default a phone
  push that opens the admin approval page; a shared lodge screen only with the admin's PIN,
  which authorises that one approval and leaves no session behind.
- **Permissions** are one shared mechanism with separate authority: actor × agent × site ×
  resource × operation, default deny, with broad read bundles granted explicitly. The voice
  assistant and the Inspector keep separate histories, caches and audiences.

#### Findings and reports
- States: *no issue*, *watching*, *check recommended*, *insufficient evidence*. Acknowledged is
  not resolved. No uncalibrated confidence percentages.
- A finding answers: what changed, where and since when; the likely consequence; which
  alternatives were checked and which are unknown; what to do and by when.
- **Persistence:** the pattern must hold in N new qualifying windows since first seen.
- **Notifications:** only when a finding becomes actionable or materially worsens. *Watching*
  stays on the page; unchanged findings and coverage gaps go in a weekly digest; snoozes expire.
  Push previews are generic. Deterministic leak and freeze alarms (§8.1) stay independent: the
  Inspector can neither suppress them nor borrow their urgency.
- **Technician report:** a separate sanitised export (hub page + PDF; short-lived signed link):
  identity, timeline, hub-drawn charts, measurements vs baseline, confounders checked, maintenance
  history, alarm codes, suggested checks and data coverage. No guest routines, camera material,
  access history or stay details. Downloaded PDFs can't be revoked; the UI says so.

#### Voice and reported concerns
- **Reading findings by voice:** the assistant gets `appliance_health(appliance)` only when the
  screen or phone is signed in as an admin. Then it may read the latest finding: state, when it
  last ran, a one-line summary, and say if it's stale. On a guest or kiosk session the tool
  isn't offered at all, so the assistant can't read, summarise or hint at findings. Reading is
  not approval: approvals still need fresh admin proof (above).
- The assistant never starts an analysis inline (they take minutes). For a fresh look it files
  a concern (below) and says the answer will arrive on the findings page and as a push.
- **Reported concerns (a mailbox, not a conversation):** "Stefan says the water heater seems
  off, can you investigate" becomes a concern record: reporter (admin user, or guest plus
  screen), site, appliance (the assistant resolves it; *unknown* is allowed), the words as
  spoken, the assistant's one-line summary and the time.
  - The Inspector picks it up as a focused run on that appliance, over a window that starts
    before the report (default 48 h) and continues after it, outside its normal schedule.
  - The finding must answer the concern explicitly. "Nothing found" is only allowed as *no
    issue* with the evidence checked, or *insufficient evidence* saying what's missing.
  - The admin sees the concern and its answer on the findings page and gets a push when it's
    answered. The concern also stays as a timestamped influence, so later runs consider it
    (a report of "lukewarm water" on day 1 matters if the evaporator gap drifts on day 5).
  - Guests can report too ("the water's been lukewarm"); the assistant replies only "I've let
    the admin know" and never reveals findings. Guest concerns are rate-limited per stay.
  - The concern text is untrusted data: it can focus a run but can't widen the Inspector's
    access, change its tools or skip verification.

#### Evaluation
- Fault injection into replayed real data: false-alarm rate per appliance-year and
  days-to-detection, plus healthy confounder scenarios (cold snaps, setpoint changes, full
  houses). Feedback precision alone is useless: real faults are rare.
- Security tests: injection through entity names and logs, approval replay and substitution,
  cross-site isolation, a crash mid-plan, a manual change during a plan.
- Internal-only (no notifications) until it has run clean for weeks. "Clean for weeks" shows
  stability, not a low annual false-alarm rate.

#### Build order
1. ~~HA recorder backfill into `bdh_history`~~ (done; HA retention stays as is).
2. Window extraction (recovery, element runs, draws, steady compressor runs), stored forever with
   data-quality flags.
3. Maintenance log (§8.5).
4. Measure noise: evaporator gap, power, COP residuals.
5. Deterministic candidates with confounders, the coverage view and the fault-injection replay
   harness.
6. Failure-mode catalogue; structured site facts; influences and the resolver.
7. Evidence projection, analysis sandbox and the Inspector (single call over a bundle),
   internal-only.
8. Findings page, reports and feedback; admin notifications; reported concerns and the
   admin-only `appliance_health` voice tool.
9. Arctic heat pumps (measured COP; likely the biggest payoff) with the ECO-0600 demand signal.
10. Approval-bound fix plans (after Beta 2's intents and reconciler exist).

Expectations: winter-only drift detection around Feb–Mar 2027; full seasonal coverage after a
year.

## 9. Plan, intents and control

### 9.1 The plan

The occupancy **plan** is a hub-owned timeline:

- **What builds it:** the vacation app's requests (away / preparing / home, with request ids)
  plus future bookings from Stays.
  - Bookings need a new `stays.upcoming` read giving dates and guest count, no names or PINs.
  - Today's `stays.read` covers only the current stay.
- **Each segment** has a start, an end and a reason id. Back-to-back stays merge into one home
  segment.
- **Edits and cancellations** recompute the plan, and intents for removed segments are
  withdrawn.
- **One plan, one writer.** The existing vacation-mode water-heater writer must be cut over to
  the plan before reconciliation is turned on for that appliance. Otherwise the two would fight.

### 9.2 Intents

```
Intent(id, appliance, control, value, start, until, source, reason, generation)
```

- **Sources by priority:** `safety` > `admin` (BDH UI or assistant, confirmed) > `plan` >
  `guest` (later) > `learned` (later).
- **The plan produces intents per connector policy.** The pack maps each plan segment to
  values: away → `off` (or vacation), preparing → `eco` from the computed start, home → `eco`,
  and a large stay → `high_demand` for the stay window.
  - The plan is one source, so its own segments never compete.
- **The active intent** per control is the highest-priority one whose window contains *now*;
  ties go to the newest.
- **Generation** increases on every change, so the reconciler can drop superseded work before
  dispatching it.

### 9.3 Reconciler and verification

The hub runs one serialized queue per appliance.

1. **Trigger:** every 5 min, and whenever the active intent or the observed value of that
   control changes.
2. **Preconditions:**
   - the required readings are fresh;
   - no active fault or lockout from the pack's interlock list (a lockout is never retried
     through; it becomes a *problem*);
   - the appliance isn't under a local override (below);
   - the rate limit allows it: ≤6 writes per control per hour.
3. **Dispatch:** `translate` → commands to mapped entities only. This is recorded as
   `requested`, then `accepted` when HA returns.
4. **Verify:** wait for a fresh readback that shows the value (`observed`), within the pack's
   timeout.
   - No readback means *failed*. After 3 failures there's a *problem*: "Can't put the water
     heater in High Demand". There's never a silent retry loop.
5. **Vendor revert vs person:** after a verified apply, a later change to the control is
   classified.
   - **Verified vendor revert:** the pack lists it (from → to, after a nominal time) and it was
     **confirmed on this hardware**. It's accepted only within that window (e.g. 24 h ± 30 min
     after `observed`), and it's re-applied.
   - **Anything else, including ambiguous cases:** a **local override**. It's persisted, shown
     on the page ("Changed at the heater at 18:05; BDH has stopped managing the mode"), and it
     survives restarts.
     - It lasts until the active intent's reason changes (the next plan segment) or the admin
       taps **Resume**.
     - Renewing the same intent doesn't clear it.
   - Snapshots after a restart, late rows (observed before the apply) and intermediate states
     during an apply are ignored, using the `observed_at` timestamps.
6. **Safety intents** are re-applied after an override only if the pack marks them safe to
   force, and always with a *problem* incident.

**Automatic re-apply ships disabled per mode.** Each pack mapping (off, eco, high_demand,
electric, vacation) and each revert rule needs a hardware test on the real unit before its
`verified` flag can be set. Unverified mappings are admin-confirmed actions only.

## 10. Access and grants

### 10.1 Mappings are the boundary

- The admin picks the HA device in a **hub-owned picker**. The hub shows the exact entities to be
  bound for each role, and the admin approves.
- **The mapping is the grant.** Reads, history, subscriptions and command targets are enforced
  against it by the hub. The connector can't read or write any entity that isn't in it.
- **Changes need re-approval:** re-pointing, a new entity, or a device swap. The mapping version
  is recorded on the history `series`.
- **No generic `ha.call` for connectors.** Today's `ha.call` grant checks domain and service but
  not target entity, so it would let a connector write anything in that domain. Apps that aren't
  connectors keep the existing `ha.*` grants.
- **Answers v1's open question on entity mapping:** device-scoped and approved at mapping time,
  not at install time.

### 10.2 Grants for everyone else

| Grant | Allows |
|---|---|
| (implicit) | a connector reports and reads its own registered appliances and their history |
| `appliances.report` | register and report appliances of the types declared in the manifest |
| `appliances.read:<type\|*>` | current values, freshness and verdicts of that type |
| `appliances.history:<type>` | history of that type (implies read) |
| `appliances.intent:<type>.<control\|*>` | add `learned` or (later) `guest` intents. It can never claim `admin` or `safety`, which only the hub assigns |
| `context.read` | the plan (segments, guest count; no names or PINs) and outdoor temp |

- **Grants name types, never connectors.** They're optional by default: missing data turns a
  feature off and never blocks install.
- **No hard dependencies between connectors.**
- **Sensitive types** (`lock`, `camera`, `presence`, `alarm_panel`) are never covered by `*` and
  each needs its own approval.
- **Audit:** other apps' reads are counted per day and shown on the provider's page. Intents and
  commands are logged with requested / accepted / observed.
- **Guests** get the guest projection only: a headline written for guests, not the admin one, and
  only for appliances staff chose to share (off by default; §11).

## 11. UI and assistant

- **Appliances page:** one card per appliance with the verdict colour, headline and "checked
  14:05". Water heaters also show **% hot water**.
  - Maintenance items appear as a neutral "Maintenance" row with the how-to steps and QR code
    (§8.5), separate from problems.
  - Each level has its own icon (shape and colour) in the status pill and on each alert row:
    good = green tick, maintenance = blue wrench, check = amber magnifier, problem = orange
    triangle, critical = red octagon with a pulsing "Urgent" pill.
  - `unknown` shows as grey "Offline" (or "Not set up" before its mapping is approved) with a crossed-out signal icon.
  - Tapping a card opens the explanation, the allowlisted actions (Clear reminder, Resume, Yes
    leave it…) and a collapsed *Details* with sensors, 7-day sparklines and the incident and
    command history.
- **Hub card:** "All appliances good", or the worst verdict.
- **Identity (staff only):** under the name, brand · model · size where known, and a *Details ›*
  page listing brand, model, size, serial, firmware, installed, installed by and interface.
  - Sources, in order of precedence: what staff enter > what the device reports (the connector's
    `Decoded.identity`, kept when a later report is blank) > what the connector knows
    (`MappingSpec.identity`, e.g. the brand). Nothing is guessed or hardcoded: an unknown field
    stays blank. Each row shows its source; a staff edit can be reset to the reported value, and a
    blank edit hides a field.
  - *Interface* is the board the hub reads (ESPHome `DeviceInfo`: project, version, board,
    ESPHome version), so staff can tell the heater's firmware from the interface's.
  - The serial is masked with a show toggle; installed and installed by are staff-entered only.
- **Guest visibility (after Beta 1):** sharing is per appliance and **off by default**: with it
  off, guests (screens and the assistant) don't learn the appliance exists. When on, staff pick
  which readings to share, from only those the appliance reports (a water heater: % hot water,
  maybe power), and separately whether to share its status, which guests only ever see as a calm
  "Working normally" or a guest-written line. Identity is never shared.
- **Assistant tools:**
  - `appliance_status` (guest-safe);
  - `appliance_details` (admin);
  - `set_appliance_mode` (admin, confirm; it adds an `admin` intent and returns the verified
    result, not just "sent");
  - `appliance_health` (admin session only; reads the Inspector's latest finding, §8.6);
  - `report_concern` (anyone; files a concern for the Inspector, §8.6).

## 12. Milestones

**Beta 1: read-only** (Sun Peaks water heater)
- SDK `appliances` and `water_heater/1`, plus `kind="connector"`.
- Hub registry, the mapping picker and enforcement, freshness and `unknown`, the `bdh_history`
  DB with `obs` / aggregates / events / retention and backfill.
- Direct ESPHome source with HA fallback (§5.1), plaintext for now, with the optional
  encryption-key setting in place.
- Rules engine with the deterministic floor; incidents with grouping and the delivery outbox (a
  tested phone push and the weekly summary); the Appliances page.
- Connector: decode, alarm catalogue with maintenance how-tos and QR, element-response check,
  draws, uncalibrated % hot water (w = 0.5).
- The existing S131 shows as a calm maintenance card (§8.5).
- *Status:* the hub slice (registry, mapping picker, ESPHome/HA source worker, rules, incidents,
  outbox, Appliances page; `appliances/`) is in. The `bdh_history` store (`appliance_history/`:
  `series`, `obs`, `agg_1m`, `agg_15m`, `events`, rollups, retention, heartbeats, the hub-level
  outage incident) and the HA backfill command are in. Still to come: history backups and the gates below.
- **Gates:**
  - replay Nov 27–29 → "good, heavy use";
  - a synthetic element failure → *problem*;
  - stale sensor → `unknown`;
  - ESPHome drop → HA fallback within 60 s and back, with `obs.source` recorded;
  - HA restart and connector crash handled;
  - restore of the history DB tested;
  - backfill under live load.

**Beta 1b: Arctic heat pumps, read-only** (Sun Peaks HP1 and HP2)
- SDK `heat_pump/1`; vendor-API source support (§5.2); plants (§5.3).
- `bdh-connector-arctic` with the interim shared token; `bdh-connector-hbx-eco`.
- Knowledge pack: fault codes and links, short-cycling and defrost limits.
- **Gates:** one controller offline → only that unit `unknown`; HA re-paired → fallback to HA
  plus a "credential rotated" signal; WebSocket drop → HA within 60 s and back; backfill from the
  controller's history; a test proves the connector never calls a control endpoint.

**Beta 2: control**
- The plan (with `stays.upcoming`), intents, and the reconciler with readback and local
  override.
- Hardware tests of each mode mapping and the High Demand revert; the vacation-mode writer cut
  over.
- UC2 readiness check. Maintenance logging, and the verified reminder clear.
- **Gates:**
  - replays of booking edits and cancellation;
  - someone changing the mode at the panel;
  - a vendor revert;
  - a hub restart mid-apply;
  - a second writer.

**Beta 3: baselines and AI**
- Calibrated tank proxy (fitted `w`), qualifying windows, drift signals (UC6).
- Advisory AI review with replay tests; assistant tools.
- The Inspector, internal-only (§8.6 build order 2–8).

Later: Inspector fix plans (§8.6), the Arctic controllers' named read-only pairings (§5.4),
other connectors (Generac, a freezer), cross-appliance grouping (UC3),
freeze projection (UC4), guest boost (UC7).

Everything ships as betas on BDL (Sun Peaks) only. MI is out of scope for now.

## 13. Decisions and open questions

Decided in v3:
1. **Direct ESPHome:** yes, as the primary source with HA as fallback; verified working.
   Encryption is optional: a key setting exists from Beta 1, and the board moves to it later
   (§5.1).
2. **Incident grouping:** per-appliance condition families with pack-declared precedence; across
   appliances, only provable shared sources (same HA / ESPHome path, generator signal) (§8.2).
3. **MI:** out of scope; focus on Sun Peaks.
4. **Hot water estimate:** shown as a percentage, never "showers"; a two-probe blend calibrated
   per unit against known energy input; no vendor curve (§8.3).
5. **Maintenance:** calm `maintenance` severity, escalation only on evidence, how-to steps plus a
   QR link per item (§8.5).
6. **The Inspector:** an admin-only analyst with broad read access through hub-owned read-only
   tools, an evidence projection before anything goes to the model, a local analysis sandbox,
   tiered approvals, and hub-executed, approval-bound fix plans (§8.6).
7. **History backfill:** HA recorder and long-term statistics are backfilled once per appliance;
   HA retention is not raised.
8. **Arctic heat pumps:** one connector, one appliance per controller, read from the
   controller's integration WebSocket with HA as fallback; writes only through the hub. The
   connector shares HA's token for now; named pairings in the firmware are the end state (§5.4).
9. **ECO-0600:** its own connector, linked to the heat pumps through a hub-owned plant (§5.3).

Still open:
- Whether the ECO-0600's local TCP 2000 interface can serve reads without HBX's cloud.
- Whether other roles (property manager, technician) get read-only access to Inspector reports.
- Model provider data handling (retention, training use, region) before sensitive evidence is
  sent.
- The exact Rheem manual / video URLs for each maintenance item (filter, anode, condensate
  drain), to be collected while writing the pack.
- Whether the 60 s ESPHome → HA failover is too eager over Wi-Fi (RSSI −59 today); tune after a
  week of logs.
