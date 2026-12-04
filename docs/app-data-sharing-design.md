# App-to-app data sharing (typed datasets)

Status: v1, 2026-12-03, reviewed (GPT-6 review: architecture, security/privacy, consumer
logic; findings folded in). First users: Calendar (provider) and Flights (consumer).
Related: `apps-and-connectors-design.md` §6.3 (contracts) and §7 (grants name contracts).

## 1. Why

Apps that can use each other's data are what make the hub more than a set of widgets. The
first case: Flights should notice the flight in Stefan's calendar (`PUW ➤ SEA Alaska Flight
2152`, Dec 18) and track it without anyone typing it in.

Apps can already share files (`broker/shares.py`): Sun Peaks events publishes an `.ics` that
Calendar reads. That mechanism has three gaps for this case:

1. **Only files.** Allowed types are `text/calendar` and images; no structured, validated data.
2. **Grants name a provider and a share,** made by hand on the provider's Sharing card. The
   admin can only grant once both apps are installed.
3. **Install order is unhandled.** A consumer installed before its provider sees nothing, and
   nothing prompts the admin when the provider arrives.

## 2. Goals and non-goals

Goals:
- **G1 Consumers depend on contracts, not apps.** Flights reads `calendar.upcoming/1`; it
  doesn't know that `hub_calendar` provides it.
- **G2 Providers don't know their consumers.** Calendar publishes what it has and never calls
  Flights. (So Calendar doesn't parse flights; see §4.2 for why the contract is generic.)
- **G3 Works with sleeping apps.** Neither app needs the other to be awake.
- **G4 The admin approves once, in plain language, in whichever order apps are installed.**
- **G5 Least data.** A contract carries only what consumers need.
- **G6 Reuse what exists:** share tables, quota, gc, `_shares/` events, the permission
  approval flow, the SDK shares client.

Non-goals (v1): live queries (sleeping providers; lets consumers probe), writes back to the
provider, cross-hub sharing, third-party contract namespaces.

## 3. Model

```
 provider app                      hub (Postgres)                     consumer app
 ────────────                     ──────────────                     ────────────
 put_blob(json) + publish ──RPC──► check: allowed provider, schema
                                   ShareBlob + ShareRevision
                                   event _shares/<provider>/<contract> ──► (if awake)
                                                                ◄──RPC── open(provider, contract)
                                                                         reconcile
```

- A **contract** is a hub-defined, versioned JSON schema, e.g. `calendar.upcoming/1`.
- A **dataset** is one provider's latest validated snapshot of a contract, stored as an
  `application/json` share (normal slug name, e.g. `calendar-upcoming`) that declares
  `contract: calendar.upcoming/1`.
- **Pull, not push.** The provider publishes a full snapshot when its data changes. Granted
  consumers get the existing `_shares/<provider>/<name>` event, but events only reach running
  apps, so consumers also reconcile on start and on a timer, passing `if_revision` so an
  unchanged dataset costs one cheap RPC.
- **Snapshots are complete.** A row missing from the new snapshot has gone. Consumers decide
  what "gone" means for them.

### 3.1 Where it lives

Hub Postgres, existing tables only:

| Table | Use |
|---|---|
| `ShareBlob` | the JSON body (content-addressed, per provider, counted in the 50 MB quota) |
| `ShareRevision` | `(provider, name, revision, main_sha)`; KEEP=2, gc as today |
| `AppInstall.requested_permissions` / `granted_permissions` | the read grant, as permission `reads:<contract>` (§5) |

No new grant table: a read is a permission, so the catalog, install screen, update
re-approval, "declined stays declined" and narrowing rules all already exist
(`broker/services.py` `requested`/`widened`/`declined`/`upgrade`).

### 3.2 Wire format

The existing ops, extended rather than replaced:
- `shares.put_blob` accepts `application/json` (UTF-8, size-capped per contract).
- `shares.publish(name, main=<sha>, attachments=[])`: for a share that declares a contract the
  hub loads the blob, parses it and validates it against the contract **at publish time**.
- `shares.list` / `shares.open` include contract datasets the consumer may read, with a
  `contract` field.
- **Revision token:** `ShareRevision.revision` restarts at 1 when a provider is reinstalled, so
  `list`/`open` also return `rev` = the `ShareRevision` row id (a Postgres sequence, never
  reused) and `open` accepts `if_rev`. A reinstalled provider can never answer `not_modified`
  to a consumer holding an old token.
- Share names keep the `[a-z0-9_-]` rule; the contract is a separate `contract` key in the
  `shares` declaration.

## 4. Contracts

### 4.1 Registry

- Defined in the hub, `broker/contracts/`, one module each: id, title, plain-language
  description, JSON schema, size cap, sensitivity (`personal` or `general`), and the
  **allowed providers** (catalog app ids). The SDK ships the same definitions
  (`bdh_sdk.contracts`) for local validation and test fixtures; the hub's copy is
  authoritative.
- **Versioning** as for appliance contracts: additive optional fields keep the id; anything
  else is a new major. A provider may publish several majors during a transition.
- Adding a field or a provider is a hub change, reviewed like a permission change.

### 4.2 `calendar.upcoming/1`

```json
{
  "generated": "2026-12-03T17:00:00Z",
  "events": [
    {
      "id": "f4:c1a2…@google.com",
      "occurrence": "",
      "title": "PUW ➤ SEA Alaska Flight 2152",
      "start": "2026-12-18T18:53:00Z",
      "end": "2026-12-18T20:16:00Z",
      "all_day": false,
      "location": "Pullman/Moscow Regional Airport"
    }
  ]
}
```

- **`id`**: stable across edits of the event: `<feed id>:<ics UID>` for feed events,
  `local:<pk>` for hub events. Never derived from the start time (Calendar's display row ids
  are; those aren't reused here).
- **`occurrence`**: empty for single events; the RECURRENCE-ID (UTC ISO) for one occurrence of
  a recurring event. `(id, occurrence)` identifies one occurrence and survives time edits.
- **`title`** ≤200, **`location`** ≤200, **`start`/`end`** UTC ISO, **`all_day`**.
- **Not included:** notes, attendees, organiser, URLs, images, feed names.
- **Window:** now−1 day to now+30 days. Max 2,000 events, max 1 MB.
- **Sensitivity:** `personal`.

**Which events are shared** (Calendar decides; the default is conservative):
- Per-feed switch **"Share with other apps"**: off for new feeds, and off for feeds supplied by
  other apps (e.g. Sun Peaks events). For this rollout Stefan turns it on for his Google
  calendar.
- Hub-local events: shared unless made by a guest; **guest-stay events are never shared.**
- Hidden feeds are never shared.

Why generic and not a flight-specific contract: a `calendar.flights/1` would put flight parsing
in Calendar (breaks G2) and need a new contract per consumer. The privacy cost of the generic
one is contained by the feed opt-in, the field list, and the consumer rules in §6.3 (Flights
keeps nothing it didn't match).

### 4.3 Publish checks

For a contract name:
1. The publisher is identified by its **authenticated install token**, never by the payload,
   and must be in the contract's allowed providers.
2. The provider's catalog entry and runtime manifest both declare the contract under `shares`.
3. The referenced blob is UTF-8 JSON, under the size cap, and validates **strictly** (unknown
   fields rejected, so data can't be added past review).
4. Then the normal path: revision CAS, gc, notify (§8: publish rate limit).

Invalid publishes fail with `invalid` and a reason; the previous revision stays.

### 4.4 Multiple providers

Several allowed providers may publish the same contract. The consumer gets one dataset per
provider from `list` and reconciles each; rows are keyed by `(provider, id, occurrence)`.

## 5. Grants and approval

### 5.1 A read is a permission

- The consumer's catalog entry and manifest declare
  `reads=[{"contract": "calendar.upcoming/1", "why": "Finds flights in your calendar and
  looks them up on FlightAware to track them."}]`.
- The catalog generator turns each into the permission **`reads:calendar.upcoming/1`** in the
  entry's `permissions`, so approval happens **before the app starts**, from digest-bound
  catalog data, exactly like `alerts` or `ha.call:…`. At manifest load the hub checks the
  runtime manifest's reads against the catalog permissions; a read not in the catalog is
  ignored and logged.
- `open`/`list` for a contract require: `reads:<contract>` in the consumer's
  `granted_permissions`, **and** the provider is an allowed provider of that contract.
- **Contract names are never authorised through `ShareGrant`.** The legacy Sharing card hides
  contract shares, and `manage_share_grant` rejects them, so the hand-made file-share path can't
  bypass consent or outlive a revoke. File shares (Sun Peaks events → Calendar) are unchanged.

### 5.2 What the admin sees

On the install (or update) screen, with the other permissions:

> ☐ **Read your upcoming calendar events** — titles, times and places for the next 30 days,
> from calendars you've chosen to share (not notes or attendees).
> *Flights:* "Finds flights in your calendar and looks them up on FlightAware to track them."
> Currently provided by: **Calendar** · or: *No app provides this yet.*

- `personal` reads start **unticked**; the admin ticks once. `general` reads start ticked.
- The consumer's app page lists "Reads: Upcoming calendar events" with **Revoke** (narrowing,
  no re-approval needed). The provider's app page lists "Read by: Flights".

### 5.3 Install order and lifecycle

Because the permission names the contract, not an app, the order doesn't matter.

| Case | What happens |
|---|---|
| **A. Consumer first, no provider** (Flights, no Calendar) | The read is on Flights' install screen with "No app provides this yet". Ticked → granted. Flights' `list` is empty; its page shows "Add the Calendar app to find flights in your calendar". |
| **A′. …admin leaves it unticked** | It's in `requested_permissions` but not `granted_permissions`, i.e. **declined**. Existing rule: never asked again on updates. Flights shows "Calendar reading is off — turn it on in Settings → Apps → Flights". |
| **B. Provider installed later** (Calendar after Flights) | Nothing to approve: if Flights' read was granted in A, Calendar's first publish reaches it. Calendar's install screen shows **"Flights will be able to read: upcoming events from calendars you share"** so the admin sees it, with a link to revoke on Flights' page. If it was declined (A′), it stays off; the line says "Flights asked to read this; it's off". |
| **C. Provider first, consumer later** | Normal case: Flights' install screen says "Currently provided by: Calendar". |
| **D. Update adds a read** | `widened()` reports it; auto-update holds and the update waits for approval (existing `ReapprovalRequired` path). An update that **drops** a read removes it from both lists (existing `upgrade()` filtering). |
| **E. Provider uninstalled** | `forget()` deletes its datasets. The uninstall confirmation names readers: "Flights reads upcoming events from this app." Never blocks. Consumers see the provider gone from `list` (§6.2). |
| **F. Provider reinstalled / another allowed provider installed** | No re-approval: the consent was to "upcoming events from calendars you share" from the contract's allowed providers, a list only a hub change can extend. New install uuid → new revision token, so consumers refetch. |
| **G. Consumer uninstalled** | Its `AppInstall` row and permissions go; reinstall asks again. |
| **H. Revoked** | Permission removed; `open` → `forbidden`; consumers stop adding (§6.2). The `declined` rule then keeps it off across updates until the admin turns it back on. |

Every approval is on an admin screen; there's no prompt on the display.

### 5.4 Headless installs

`app_install` already takes `--permissions`; `reads:calendar.upcoming/1` is passed like any
other permission. Without it, personal reads are left declined.

## 6. Consumer behaviour

### 6.1 SDK

```python
from bdh_sdk import contracts

for ds in contracts.open_all("calendar.upcoming/1"):  # one per granted, allowed provider
    ds.provider, ds.rev, ds.data                       # data schema-checked again locally
contracts.state("calendar.upcoming/1")                 # "granted" | "declined" | "no_provider"
contracts.on_change("calendar.upcoming/1", handler)    # wraps the _shares/ event
contracts.publish("calendar.upcoming/1", data)         # provider: validate, put_blob, publish
```

Data is untrusted user text: escape on render, never treat as URLs or markup, cap lengths.

### 6.2 Reconcile rules (all consumers)

- Reconcile on start, on change events, and on the consumer's own timer. Idempotent.
- Rows keyed by `(provider, id, occurrence)`.
- **Confirmed removal** (provider gone from `list`, or `forbidden`): clear the cached dataset
  and drop queued work from it; keep what was already derived. **Transient failure** (RPC
  error, timeout): keep everything, retry later.
- Work that's due (e.g. retries) runs on the timer even when the dataset is unchanged.

### 6.3 Flights

Stefan's decisions: auto-add; popups and phone notifications on; a removed flight is never
re-added.

**Lifecycle.** Flights is `on_demand` today and doesn't wake on events. It gains
`wake_every=1800`; each wake reconciles calendars and polls due flights. (Flights already
schedules its own polls; this only bounds how stale the calendar view is.)

**1. Candidates.** For each event in the window, match title then location against flight
patterns: airline name or IATA code + number (`Alaska Flight 2152`, `AS 2152`, `AS2152`,
`Flight AS2152`, `Delta 123`, `DL123`), with an airline-name → IATA table in the app; an
optional route (`PUW ➤ SEA`, `PUW-SEA`, `PUW to SEA`, `(PUW → SEA)`) whose airport codes are
checked against the known-airports list. No flight number → not a candidate (no guessing).

**2. Keys.**
- Source key `(provider, id, occurrence)`.
- Flight key `(ident, departure date at origin)`, e.g. `AS2152@2026-12-18`, once resolved.

**3. Skip** if: auto-add is off; any **dismissal** matches (step 6); the flight key is already
tracked; departure is past or >30 days out; the candidate is in backoff.

**4. Resolve** (the only paid step):
- Query by flight number over a **UTC interval** of event start ±12 h (not a hub-tz day),
  using the `/flights` (live) or `/schedules` path as `search()` does today.
- Accept a result only if its departure is within ±3 h of the event start **and**, when the
  title gives a route, both origin and destination match. Exactly one result must pass;
  zero or several → `unresolved`.
- Results are cached by `(ident, UTC interval)` so the same flight in two feeds or two providers
  costs one lookup.

**5. Track** with `popups=True` and `source={"provider", "id", "occurrence"}` (no title is
stored). The flight card says "Added from your calendar". Insert is atomic with a recheck of
dismissals and existing flights (a lookup can race a removal).

**6. Dismissals.** Removing an auto-added flight writes, in the same store write:
- a dismissal for its **flight key** (`AS2152@2026-12-18`): stops re-adds from any feed or
  provider; and
- a dismissal for its **source key + ident**: stops re-adds when the event's time is edited.
- A different flight number on the same event (a rebooking) matches neither, so it's added.
- Dismissals are kept until 7 days after departure; pruning them is separate from pruning
  finished flights. Manual removal of a manually added flight writes no dismissal.

**7. Event changed or deleted** after tracking: the tracked flight stays (removing it silently
is worse; the person may still be flying).

**8. Paid-API budget.**
- Automation has its own cap: at most **10 lookups a day** and at most **10 auto-added
  flights** tracked at once (of the 20-slot limit).
- Automation stops when the month's AeroAPI spend reaches **80 %** of the budget, keeping the
  rest for manual searches and for polling flights already tracked. Spend is reserved
  atomically by the existing `aeroapi._reserve()`/`store.spend()` path for both manual and
  automatic calls.
- `unresolved` and failed candidates back off (1 day, then 3, then give up for that flight key);
  attempt state is persisted so restarts don't retry.

**9. Notifications.** Popups are on for auto-added flights. Phone notifications go through the
existing HA `notify.*` targets and per-event switches, which must be set up; the Flights
settings page shows a warning when calendar auto-add is on but no phone target is configured,
and the milestone check (§10) confirms an auto-added flight produces both a popup and a phone
notification.

**10. UI.** Settings → "Add flights from your calendar" (on). Banner states from
`contracts.state()`: no provider / declined / on. Calendar-sourced flights have a small
calendar mark.

## 7. Provider behaviour: Calendar

- Builds the snapshot from the same occurrence expansion the display uses, filtered by §4.2's
  sharing rules, with stable ids from the ICS UID / local pk.
- Publishes when the snapshot hash changes, checked: after each feed refresh, after a local
  event is added/edited/deleted, after a feed's share switch, visibility or removal changes,
  and **on every start/wake** (so a first install, a restored provider or a missed publish
  heals within the hourly wake).
- If refreshing a feed fails, its last good events stay in the snapshot until the feed's usual
  staleness rule drops them, so an outage doesn't look like "all events deleted".
- Oversized snapshot (>2,000 events): keep the earliest 2,000 and log it.
- Manifest/catalog: `shares=[{name: "calendar-upcoming", contract: "calendar.upcoming/1",
  type: "application/json", title: "Upcoming events"}]`.

## 8. Security and privacy summary

- **Consent:** personal reads start off; approval is from catalog data before the app runs;
  revocation is one click and sticks (declined rule).
- **Least data:** strict schemas, no notes/attendees/feed names; feeds opt in; guest events and
  app-supplied feeds excluded by default; Flights persists only matched flights and keys, never
  raw titles; the read's `why` discloses the FlightAware lookup.
- **Provider spoofing:** only allowed providers, identified by install token, can publish.
- **No bypass:** contract shares are invisible to the legacy grant path.
- **Untrusted content:** consumers escape and length-cap everything.
- **Cost abuse:** automation caps, 80 % budget floor, lookup cache, persisted backoff (§6.3.8).
- **Limits:** per-contract size cap, per-provider quota, at most one publish per contract per
  60 s (extra publishes coalesced).
- **Audit:** permission grant/revoke is in the broker audit log with the admin's username.

## 9. Changes by component

**Hub (`BlackDiamondHub`)**
- `broker/contracts/` registry with `calendar.upcoming/1`.
- `shares.py`: `application/json` blobs for contract shares; `declared()` reads the `contract`
  key; publish-time provider + schema checks; `list_for`/`open_share` authorise contract shares
  by `reads:` permission only; install-scoped revision tokens; publish rate limit.
- `manage_share_grant` and the Sharing card skip contract shares.
- Install/update screens: plain-language read rows (personal unticked), provider-availability
  line; provider install screen lists readers; app pages "Reads"/"Read by"; uninstall
  confirmation names readers.
- Manifest load checks runtime reads ⊆ catalog permissions.
- Tests: schema rejects (unknown field, oversize, wrong provider, spoofed provider), the cases
  in §5.3, legacy-path rejection, revision token after reinstall, notify fan-out.

**SDK (`bdh-sdk`)** — `reads=[{contract, why}]` and `shares[].contract`; `reads:<contract>`
permission syntax; `bdh_sdk.contracts`; `FakeBroker` support; catalog generator emits the
permission. Runtime pin bump in supervisor.

**Catalog** — schema accepts `reads:` permissions.

**Calendar** — publishing (§7), stable ids, per-feed share switch.

**Flights** — `wake_every`, parser (table-driven tests: Alaska, Delta, United, Air Canada,
WestJet, Southwest; Google/Outlook/TripIt title styles), resolver, dismissals, caps, UI.

## 10. Milestones

1. **Hub + SDK + catalog:** registry, checks, `reads:` permissions, screens, tests.
2. **Calendar beta** publishes `calendar.upcoming/1`; turn sharing on for Stefan's Google feed.
3. **Flights beta** consumes it.
4. **Verify on MI:** grant the read; AS2152 on Dec 18 appears with popups on and a phone
   notification fires for an enabled event; remove it and confirm it doesn't come back; edit
   the event time and confirm it still doesn't; reinstall Calendar and confirm Flights keeps
   working with no re-approval.
5. Promote to stable after a few days.

## 11. Open questions

- Later consumers: Announcements ("leave for the airport"), the assistant (calendar as
  context), and Flights publishing `flights.upcoming/1` for Announcements/Shuttle.
- Moving the existing file shares (Sun Peaks events → Calendar) onto `reads:` permissions.
