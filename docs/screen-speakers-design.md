# Wall screens as announcement speakers (design, rev 3)

Issue: blackdiamondhub/BlackDiamondHub#597. Status: design for review, no code yet.
Rev 3, 2026-12-26 PT. Base: hub `main` 27f9169, bdh-sdk 0.68.0, BDH Display 1.23 (code 37).
Rev 3 answers the reviewer's rev 2 findings 1-6 and UX's rev 2 items 1-5.

Stefan's rulings on #597:

- **Q1:** screens are always silent in the display's quiet hours.
- **Q2:** a busy screen is skipped and reported failed.
- **Q3:** audio only.
- **Q4:** the label suffix rule.
- **Q5:** one volume per screen.
- **UX ruling 3:** during talk-back, alert speech is dropped; during a voice conversation it is
  held.

## 0. Scope cut for v1 (recommended)

The risk in rev 2 was pairing a spoken `Alert` with an `announce` for the same event (SDK
occurrences, a fallback that speaks the alert after a silent pop-up, hand-off when an ack never
arrives). Rev 3 offers two scopes.

**Option A, recommended: screens play only explicit `announce()`/`play()` targets, and apps
that can push alerts don't get screens.**

- Alert speech is unchanged, apart from UX ruling 3 (§5.3), which is page-local and separable.
- An app is offered screens (`list_speakers`, `devices`) and may play on them only if:
  - it does **not** hold the `alerts` grant; **or**
  - it is on the hub's `SCREEN_SPEAKER_APPS` allowlist. The allowlist is for apps checked not to
    speak through alerts, and for those apps the broker drops `speak` and `resound` from every
    `alerts.push`. That makes the check enforced, not assumed.
- Hub callers such as the Settings -> Speech Test are not apps and always see screens.
- **Never twice, by construction:**
  - An app that can make a screen speak through an alert can't also target it.
  - An app that can target it can't make it speak through an alert.
  - There is no timing, text match or correlation involved.
- An app that isn't eligible and passes a `display:` id anyway (a stale pick, a hand-made id)
  gets `unsupported`, reason `app_speaks_alerts`.
- **Effect today:** Timers and Shuttle (which hold `alerts` and speak through it) don't get
  screens. Their alerts already speak on every screen. Announcements does. SmartHQ does if it
  lacks `alerts`, or once it has been checked and allowlisted. The implementation PR lists each
  of the four picker apps' grants and its verdict.
- **What drops out of rev 2:** the SDK change (no 0.69, no occurrence), the alert/announce
  pairing, `alert_say`, the companion hand-off, and app changes to Timers and Shuttle. Shuttle's
  suffix regex (UX item 2 of rev 1) moves to v2, because Shuttle isn't offered screens in v1.

**Option B: pairing now.** This is rev 2's §6 plus the reviewer's findings 2-3:

- occurrence only when explicitly shared, never generated;
- the field on both broker paths;
- audience, binding and still-open rechecks before any fallback;
- "unconfirmed" when an ack is missing.

It needs SDK 0.69, Timers and Shuttle betas, and the largest test surface. **Not recommended
for v1.** It is kept as the outline for v2 (§12).

The rest of this doc is Option A.

## 1. Goal

Every enrolled wall screen appears in the speaker picker of every app allowed to use it (§0).
An announcement sent to a screen plays the hub's speech clip on that screen's own speaker. The
caller gets an honest result for each speaker, where `played` means the speech was confirmed to
start.

## 2. How it works today (facts the design relies on)

**SDK and broker.**

- `list_speakers`, `devices`, `announce(..., detail, respect_quiet_hours)` and `play(..., night,
  detail)` go through the broker under grant `speakers`.
- The broker passes ids through opaquely and ignores payload keys it doesn't know.
- `alerts_push` builds the `Alert` from an explicit allowlist of fields.
- The broker knows the calling install and its grants for every op.

**Hub speaker layer** (`hub_settings/speakers/`, #403-#413):

- `plan()` routes:
  - `sonos` -> `sonos` (falls back to `ha_media`);
  - `alexa` -> `alexa`;
  - any other kind -> `ha_media`.
- `deliver()` runs only the routes it knows and silently skips any other.
- `announce_clips()` returns **one joined MP3** (`audio.join`, frames back to back, **no GAP**) or
  **two clips, chime then speech**, when the speech isn't 24 kHz mono MP3. `GAP` exists only
  between separate clips.
- Results:
  - With `respect_quiet_hours`, quiet speakers aren't failures.
  - Every id quiet -> `"quiet"`.
  - `AnnounceError` is raised only when every id failed.
- The Settings -> Speech Test calls `announce(text, [id])` and shows "Sent to the speaker."

**Screens.**

- Pages at least 1280 px wide open `ws/hub/alerts/` on the one web daphne, which also serves the
  broker port.
- A page is bound to an enrolled `WallScreen` when its session carries `SESSION_DEVICE`, written
  by the kiosk's **native check-in** (`POST /wall-screens/device/check-in/`, the screen's
  credential and the WebView's own cookie, `{"version": ...}`).
- The binding is read once, at `hello`.
- **The hub keeps the APK version:** `check_in` stores `WallScreen.app_version` (from the
  check-in body) and `last_seen`.
- The kiosks load the hub over **plain HTTP on the LAN**. Chromium doesn't send `Sec-Fetch-*`
  request headers to non-secure origins, so rev 2's server-rendered ticket could never reach a
  kiosk.

**Kiosk APK 1.23.**

- On every top-frame load, `wallScreenPageLoaded`:
  1. creates a `WebMessageChannel`;
  2. posts one port to the **main frame only, and only if its origin is the hub's**;
  3. then checks in natively.
- After enrolment it does not check in until the next page load. After a sign-in redemption
  changes the cookie, it tells the page `CHECKED_IN`.
- Autoplay is allowed (`setMediaPlaybackRequiresUserGesture(false)`).
- Talk-back is native (`TalkSession`), started by the camera app's iframe through
  `BDHDisplay.talkStart`. The conversation state is native too.
- `onReceivedHttpError` and `onReceivedError` log the full request URL, query string included.

## 3. Screen identity and eligibility

### 3.1 Id, inventory and switch

- The id is `display:<WallScreen.public_id>`. Screen speakers are **synthesised** from
  `WallScreen` (`ScreenRow`, `kind="display"`, caps `audio` only). They are never `Speaker` rows,
  so an older image can't see them (§8).
- The per-screen "Offer for announcements" switch is in a new table,
  `ScreenSpeakerSetting(public_id unique CharField, enabled)`. It has no foreign key, and a
  missing row means enabled.
- `rows()`, `pairs()`, `devices()`, `resolve()` and the Settings -> Speech table merge both
  sources into one alphabetical list. There is no "All screens" entry.

### 3.2 Speaker ticket over the native check-in (finding 1)

**Hub.** `device_check_in` also returns `"speaker": <ticket>`. The ticket is
`signing.dumps({"d": public_id, "s": sha256(session_key)[:32]}, salt="bdh.screen.speaker")` for
the session the check-in just bound. That is the WebView's own cookie session, so it works the
same signed in or as a guest.

**APK 1.24.**

- It forwards the ticket over the existing main-frame-only port as
  `{"type": "speaker", "ticket": ...}`, on the generation that checked in. A page that has gone
  never gets it (`wallBridge.alive(gen)`).
- It also checks in **right after a successful enrolment**, so a first-time screen gets a ticket
  without a reload.
- It also checks in **after every cookie change** (a redemption, or the `CHECKED_IN` path), so
  a signed-in session gets a ticket for its new session key.
- Iframes, including app iframes on other origins, never receive the port, so they never see a
  ticket.

**Page.** Only the top-level `alerts.js` sends `{"type": "speaker", "ticket", "audio": 1}` on
its socket, and it sends it whenever a ticket arrives and again after every reconnect. It
doesn't matter whether that comes before or after `hello`. It requires `BDHDisplay.audioBusy`
(§5.3).

**Eligibility.** The hub marks the socket speaker-eligible for device D only if all of these
hold:

1. The ticket verifies (7-day max age, though a new one comes with every page load).
2. Its `d` is D and its `s` matches this socket's session key.
3. The socket's session, re-read now, carries `SESSION_DEVICE == D`, and the `WallScreen`
   exists.
4. The handshake `Origin` equals the hub's web origin exactly (scheme, host, `HUB_PORT`). App
   ports 9100-9147 fail, even though cookies aren't port-isolated.
5. It is the newest eligible socket for D.

Check 3 is repeated on the web loop just before sending and when the reply arrives (§4.3).
Results:

| Socket | Eligible |
|---|---|
| Enrolled kiosk, guest or signed in | yes |
| Ordinary browser (no `SESSION_DEVICE`) | no |
| Iframe | no (no ticket) |
| Socket only claiming `kiosk: true` | no |
| App origin | no (Origin) |
| A replayed ticket on another session | no (`s`) |

**Proof on the real HTTP origin.** This is part of §9.3: a builder.mi end-to-end run over
`http://<builder LAN IP>:8000`, not localhost, with no `Sec-Fetch-*`. It covers first enrolment
(ticket without a reload), guest check-in, sign-in redemption (new session, new ticket) and an
iframe page (never eligible). It then repeats by ear on both kiosks after APK 1.24.

### 3.3 Offline, "needs update" and labels (UX items 1, 2)

Reasons when the screen can't take audio:

| State | Status | Reason |
|---|---|---|
| No bound socket | `offline` | `offline` |
| A bound socket that isn't eligible, `app_version` parses below 1.24 | `offline` | `old_kiosk` (with the version) |
| A bound socket that isn't eligible, `app_version` empty or unparseable | `offline` | `old_kiosk_unknown` |
| A bound socket that isn't eligible, `app_version` 1.24 or later (page not reloaded yet, or no ticket yet) | `offline` | `offline` |

Labels:

- The label is `"{name} (Wall screen)"`, or just `"{name}"` when the name contains "screen"
  (case-insensitive).
- Pickers add `" - offline"` as today. The Test texts use the bare label, never with
  `" - offline"`.
- The Speech table Status shows the dot plus Online or Offline, and "Needs update" with an amber
  dot for `old_kiosk`/`old_kiosk_unknown`.
- Label tests:
  - "Great room" -> "Great room (Wall screen)";
  - "Wall screen" -> "Wall screen";
  - "Lobby Screen" -> "Lobby Screen";
  - the picker form when offline -> "Great room (Wall screen) - offline";
  - Test text for an offline screen -> "Great room (Wall screen) is offline. ..." (no suffix);
  - the table Status for `old_kiosk` -> "Needs update" (amber).

## 4. Delivery

### 4.1 Messages

```
hub -> page  {"type": "speak", "id": <uuid4 hex>, "volume": <0-100>, "start_within": <ms>,
              "parts": [{"clip": <signed same-origin path>, "speech_from": <seconds or null>}, ...]}
hub -> page  {"type": "speak_cancel", "id": ...}
page -> hub  {"type": "spoke", "id": ..., "result": "started"|"busy"|"error"}
```

**Parts carry the real clip sequence and the speech boundary (finding 4).** `speech_from` is
where the speech starts inside that part, and `null` for a chime-only part.

| `announce_clips` gave | `parts` |
|---|---|
| speech only (no chime) | `[{speech, 0}]` |
| joined chime + speech | `[{joined, chime_mp3.duration}]` (no GAP, because the frames are back to back) |
| two clips | `[{chime, null}, {speech, 0}]`, played back to back with the existing `GAP` between them |
| `play()` | `[{clip, 0}]` (the requested audio counts as speech) |

`announce_clips` returns the chime length with its clips (`Clip.speech_from`), so the hub never
works the boundary out from durations.

`volume` is the hub's current `chime_volume`, read at send time (§5.1). The page never uses
its own, possibly stale, cfg for a `speak`.

### 4.2 Ack: the speech started (rev 1 finding 5, rev 2 finding 4)

- The page answers `started` only when the part with a non-null `speech_from` is playing and its
  `currentTime >= speech_from`.
- A chime that played and was then followed by a speech load or play error is `error`.
- Hub results:
  - `started` -> `played`;
  - no eligible socket -> `offline`, nothing sent;
  - sent but not started -> `failed`, with reason `busy`, `error`, `timeout` or `gone`.
- **No late start.**
  - The page drops a request it hasn't started within `start_within` of receiving it (the
    hub's deadline minus 1 s, on the page's monotonic clock).
  - On timeout the hub sends `speak_cancel`, and the page stops that id at once.
  - Late replies, and replies naming an id the hub no longer waits for, are ignored and logged
    at debug.
- The hub's deadline is `ACK_WAIT = 4 s + chime length` (the sum before the speech part).

### 4.3 Event loops

`deliver()` runs on the speakers' loop thread and hands each screen job to the web loop with
`asyncio.run_coroutine_threadsafe(screen_speak(job), alerts._loop)`. `screen_speak` runs on the
web loop and:

1. rechecks eligibility (§3.2, check 3), quiet and volume (§5.1);
2. creates and **registers** the future in `_pending[id] = (channel, future)` **before**
   `layer.send`;
3. waits `asyncio.wait_for(future, ACK_WAIT)`.

The consumer resolves the future only if the reply's socket is the registered channel and the
binding recheck passes.

A `finally` block on the web loop pops the entry. Timeouts and cancellations (the speakers'
side giving up at `CALL_TIMEOUT` cancels the task) send `speak_cancel`. On disconnect, the
consumer fails its channel's pending entries as `gone`.

Limits and edge cases:

- `_pending` is capped at 64. When it is full the result is `failed`, reason `busy_hub`.
- No web loop yet -> `offline`.
- The registry lives in the web process only. MCP and management commands see screens as
  `offline`.

### 4.4 Signed URLs and logs

- Clips are signed per hub (`salted_hmac` of the hub's own SECRET_KEY, unchanged).
  - **Test:** a path signed under one key gets 403 under another (`override_settings`).
  - **Deploy check:** an MI clip path requested at SP gets 403. The keys are content hashes,
    so only the signature can refuse it.
- **No clip URL in any log:**
  - The hub logs the request id and 12 characters of the key, never the path or `sig`.
  - The page never logs a clip path.
  - The web daphne runs without `--access-log`.
  - **APK 1.24** adds `Redact.url(uri)`: scheme, host, port and path, never the query or
    fragment, and `/speech/clip/` keys shortened to 12 characters. It is used in
    `onReceivedHttpError`, `onReceivedError` and every other `DebugLog`/`log` call that prints
    a WebView or request URL (the implementation PR lists them from a grep). A JVM unit test
    covers this.
  - The builder.mi end-to-end run fails if `sig=` appears in the container output, the hub log
    or the APK-equivalent stub log.

## 5. Behaviour

### 5.1 Quiet hours, volume and current state (Q1; rev 2 finding 5)

**Window.** The display's night window (Settings -> Display -> "Dark overnight"), in the hub's
time zone (`bdh_sdk.location.tzinfo()`):

- MI is America/Los_Angeles.
- SP follows BC's UTC-7 from 2026-11-01, with the hub's current zoneinfo.
- Dark overnight off means screens are never quiet.

**The hub decides, from current state.**

- Quiet is read **fresh** at `plan()`, at the Gate turn, and on the web loop right before
  `speak` is sent. The last read is a `database_sync_to_async` read of `display.options` and the
  zone, not a closure built earlier.
- The page does **not** apply its own `BDHSaver` night check to a `speak`: its config can be
  stale. A Dark overnight switched off is obeyed at once, with no page reload.
- `volume` is read the same way at the send point. A volume set to 0 while the job waited in the
  Gate means nothing is sent and nothing is acked: `unsupported`, reason `volume_0`.
- **Boundary.** If night begins after `speak` was sent (within `start_within`, at most a few
  seconds), the clip plays. Once quiet is decided, it is not retried.

**One rule for results, whatever `respect_quiet_hours` was.** A quiet screen is not a failure.

- `detail=True` -> `quiet`.
- `AnnounceError` is raised only when **every id** failed. A quiet id is not failed. This
  matches today's `quiet_ok` rule.
- Every id quiet -> `"quiet"` if the caller set `respect_quiet_hours`, else `[]`. Old callers
  never get a string they didn't ask for.
- **Sonos failed + screen quiet -> `["sonos:..."]`, returned, not raised.**
- Sonos played + screen quiet -> `[]`.
- `play(night=True)` doesn't override screens: the screen is `quiet` and other speakers play.
- The broker test (§9) asserts each of these shapes through `speakers_announce` and
  `speakers_play`.

**Wording.**

- Settings -> Display, Pop-up chime help: "Also sets how loud announcements play on this screen.
  0 turns them off."
- The Speech Test texts are in §7.1.

### 5.2 Volume

There is one volume per screen: the Pop-up chime volume. An app's `volume` and Max app volume
don't apply to screens.

### 5.3 Busy (Q2, UX ruling 3)

**APK 1.24.**

- `@JavascriptInterface String audioBusy()` returns `{"talk": bool, "conversation": bool}` from
  the native state. It is read-only.
- A `bdh-audio-busy` event goes to the main frame on every change:
  - `talkStart`;
  - `stopTalk` (page, replaced, error);
  - **the main-frame navigation or reload that tears down the page that started talk** (1.24
    stops talk then, if it isn't already stopped);
  - conversation start and end (`endAssistant`).
- The wake-word listener and listen holds are not busy.

**Announcements** (`speak`). Busy at receipt, while loading, or before the speech starts means
the clip is stopped and the page answers `busy`, which gives `failed`. Busy after `started`
means the clip is stopped at once, and the result stays `played`.

**Alert speech, page-local** (no pairing in v1):

- **Talk-back on:** a spoken alert's speech and chime are dropped. The pop-up still shows.
- **Conversation on:** the speech is **held**. It plays once, when `bdh-audio-busy` clears, if
  the same pop-up is still open and the alert is under 60 s old. Otherwise it is dropped.
- This applies only where `BDHDisplay.audioBusy` exists (APK 1.24). Other pages are unchanged.
- It is separable: it can ship as its own hub PR.

### 5.4 Other cases

| Case | Behaviour |
|---|---|
| Pop-up or live camera page with no talk | Plays over it, no ducking |
| Screensaver | Plays behind it, doesn't wake it (Q3: audio only) |
| Guest mode | Eligible (§3.2) |
| Frozen page | `failed`, `timeout` |
| Two screens | Parallel jobs; each answers for itself |
| Order | Screens join the global Gate |

## 6. Apps

- **Allowed apps** (§0) see screens in `list_speakers`/`devices`. Others never do.
- The filter is applied in the broker from the install's grants, passed to the hub backend
  through a hub-only context variable (`inventory.caller`). The SDK is unchanged.
- One predicate, `inventory.screens_allowed(install)` (`alerts` grant absent, or on
  `SCREEN_SPEAKER_APPS`), decides both the filter and the Settings → Speech card sentence
  (§7.2). Nothing else repeats the rule.
- **Announcements** (`buttons.py:219-224`):
  - It calls `announce(detail=True)` and counts only `played`.
  - Skips are reported separately ("Announced on 1 speaker; Wall screen is quiet overnight.";
    `unsupported`, including `app_speaks_alerts`, -> "{label} skipped").
  - "{n} didn't respond" is kept for `failed` + `offline`.
  - Ships as an app beta.
- **Timers, Shuttle:** no change in v1 (not offered screens).
- **SmartHQ:** offered screens only if eligible under §0. No copy change.

## 7. Settings UI

### 7.1 Settings -> Speech Test

The Test button calls the hub backend's `announce(text, [id], detail=True, reasons=out)`.
`reasons` is a hub-only dict; the same reason goes in the log line, for example
`display:3fa2...=display:failed(busy)`. `{label}` is the bare label.

| Result (reason) | Text | Colour |
|---|---|---|
| played | "Played on {label}." | ok |
| offline (`offline`) | "{label} is offline. Check that the screen is on and showing the hub." | error |
| offline (`old_kiosk`) | "{label} can't play announcements until its BDH Display app is updated (it has {ver}; needs 1.24 or later)." | neutral |
| offline (`old_kiosk_unknown`) | "{label} needs BDH Display 1.24 or later." | neutral |
| quiet | "Not played: {label} stays quiet overnight (Settings → Display → Dark overnight)." | neutral |
| unsupported (`volume_0`) | "Not played: {label} has Pop-up chime volume at 0 (Settings → Display)." | neutral |
| unsupported (`switched_off`) | "Not played: {label} is switched off for announcements." | neutral |
| failed (`busy`) | "Not played: {label} was busy with the doorbell or the voice assistant. Try again in a moment." | neutral |
| failed (`timeout`, `error`, `gone`, `busy_hub`) | "Sent, but {label} didn't confirm it played." | error |
| any unknown reason | the row above | error |

`app_speaks_alerts` never reaches the Test view, because the hub isn't an app. Its wording is
Announcements' "{label} skipped".

### 7.2 Speakers card and table

**Card note** (UX text):

> Sonos rooms play the chime and the message together and lower the music while it plays.
> Alexa speaks the message itself. Wall screens play it through the screen's own speaker at
> its Pop-up chime volume (Settings → Display). They stay quiet overnight and skip it while
> the doorbell talk-back or the voice assistant is in use. Apps that already speak through
> pop-ups on the screen, such as Timers and Shuttle, don't list wall screens. Other Home
> Assistant players that can announce play through Home Assistant. Switch off anything apps
> shouldn't offer (TVs, cars, groups): apps won't show it and it never plays.

The sentence "Apps that already speak through pop-ups on the screen, such as Timers and
Shuttle, don't list wall screens." (UX addition, approved with rev 3) is built at render time:

- The names are the display names of installed apps for which `inventory.screens_allowed()`
  (§6) is false, sorted alphabetically. They are not hard-coded; "Timers and Shuttle" is the
  example for today's installs.
- Joining: one name "such as Timers"; two "such as Timers and Shuttle"; three or more
  "such as A, B and C".
- If no installed app qualifies, the whole sentence is left out.
- **Test** (`hub_settings` view test, rendering the card): with Timers and Shuttle installed
  holding `alerts` and not allowlisted, the note contains the sentence exactly as above; with
  one of them allowlisted, only the other is named; with neither installed (or both
  allowlisted), the sentence is absent and the rest of the note is unchanged; an app without
  `alerts` is never named. A second assertion checks that the names in the sentence are exactly
  the installed apps that `list_speakers` filters screens out for, so the text and the filter
  can't drift.

**Table.**

- Drop "Apps may use either id".
- Kind: "Wall screen", "Sonos", "Alexa", "Home Assistant".
- Can:
  - screens: "Plays audio";
  - Sonos: "Plays audio, lowers music";
  - Alexa: "Speaks the message";
  - HA: "Plays audio".
- Status: the dot plus Online or Offline, or "Needs update" with an amber dot.
- Under Max app volume: "Doesn't apply to wall screens; they use their Pop-up chime volume."

## 8. Rollback

**What an older image sees.**

- Screens are synthesised and their switch lives in a new table with no foreign key, so an older
  image sees no screen speakers.
- Its `list_speakers` has none, and `resolve("display:...")` gives `failed`.
- Saved app picks are kept: `native_settings()` keeps unknown ids, and the broker never rewrites
  settings.
- The older image ignores the extra table and the extra `django_migrations` row.

**Rehearsal on builder.mi before merge.** The database is Postgres, populated with:

- two `WallScreen`s;
- Sonos, Alexa and HA `Speaker` rows;
- one screen switched off;
- Announcements and SmartHQ settings holding `display:` ids.

Steps:

1. **New image:** migrate, then check the list, the Test view and an announce.
2. **Old image `sha-27f9169`:**
   - the pickers have no screens;
   - `announce([screen], detail=True)` -> `{id: "failed"}`;
   - `announce([screen])` (screen-only, default) -> `AnnounceError("announcement failed on every
     speaker")`;
   - `announce([sonos, screen])` -> `[screen]`;
   - the app settings rows are byte-identical;
   - enrolling and removing a screen works.
3. **New image again:** screens are back, the switches are kept and the settings are identical.

The script is `scripts/rehearse_screen_speakers_rollback.sh`, and its log goes into the PR
description.

**APK rollback.** 1.23 ignores the `speaker` field and the hub falls back to `old_kiosk`. Connect
deletes an APK with a lower versionCode, so rolling back the APK needs a 1.25 build of the older
code, not a re-upload of 1.23.

## 9. Tests

### 9.1 Class of bug: a speaker the inventory offers is mishandled by announce

1. **Per-kind route table.** A table-driven test over every kind the inventory produces. Every
   sender is mocked; only the expected one is called, with the expected target:

   | Kind and state | Result | Target |
   |---|---|---|
   | sonos with `audio_clip` and address | `sonos` | the address |
   | sonos without `audio_clip`, HA entity online | `ha_media` | that entity (the fallback) |
   | sonos, HA entity offline | `offline` | none |
   | sonos, address only | `unsupported` | none |
   | alexa | `alexa` | the entity |
   | ha | `ha_media` | the entity |
   | display, eligible | `display` | the eligible channel |
   | display, no socket | `offline` | none |
   | display, switched off | `unsupported` | none |
   | display, volume 0 | `unsupported` | none |
   | display, app not allowed | `unsupported`/`app_speaks_alerts` | none |

2. **Unknown kind** -> `failed`/`unknown_kind`, and no sender is called. `plan()` loses its
   catch-all.
3. `deliver()`'s route table equals the set of routes `plan()` can emit.
4. `announce(detail=True)` gives one valid status per requested id, in single and mixed calls.

### 9.2 Regression cases

- **Eligibility:**
  - ticket ok;
  - ticket from another session;
  - another device;
  - expired;
  - no ticket;
  - an iframe (no port, no ticket);
  - app Origin;
  - `kiosk: true` only;
  - an ordinary guest browser;
  - an enrolled kiosk in guest mode (eligible);
  - first enrolment (ticket without a reload);
  - sign-in redemption (a new ticket for the new session; the old one is refused);
  - sign-out, removal or re-binding between send and reply -> `gone`.
- **Replies:**
  - from another socket (ignored);
  - stale: a previous request's id or after the timeout (ignored, nothing plays late);
  - `speak_cancel` stops playback.
- **Loops:**
  - the future is registered before the send and resolved on the web loop;
  - `_pending` is empty after timeout, cancellation and disconnect;
  - full -> `busy_hub`;
  - no loop -> `offline`.
- **Parts:**
  - a joined clip: the ack waits past `chime_mp3.duration`, with no GAP;
  - separate clips: the ack comes only in the speech part;
  - the chime plays, then the speech fails -> `failed`/`error`;
  - `play()` acks at 0.
- **Quiet and volume:**
  - fresh reads at every check point;
  - Dark overnight switched off while the page's cfg is stale -> plays;
  - volume set to 0 while queued -> nothing sent and no ack, `unsupported`/`volume_0`;
  - the boundary;
  - MI and SP zones at fixed instants;
  - every result shape in §5.1, asserted at `broker.rpc.speakers_announce`/`speakers_play`;
  - `play(night=True)`.
- **Busy:**
  - announce: at receipt, while loading, during the chime, after the start;
  - alert speech: dropped during talk-back;
  - held during a conversation and played once on clear (pop-up open, under 60 s);
  - dropped if the pop-up closed or 60 s passed;
  - the page harness covers all of these.
- **Allowed apps:**
  - an app with `alerts` and not allowlisted gets no screens and `unsupported` on a `display:` id;
  - an allowlisted app gets screens, and its `alerts.push` has `speak`/`resound` dropped;
  - an app without `alerts` gets screens;
  - the Speakers card sentence names exactly the apps the filter excludes, and is absent when
    none are installed (§7.2).
- **Signing and logs:** a cross-key path -> 403; no `sig=` anywhere; the APK `Redact.url` unit
  test.
- **Labels and Test view:** the §3.3 cases and every row of the §7.1 table, including an unknown
  reason.

### 9.3 Where they run

- Django tests (`hub_settings`, `hub/tests/test_alerts.py`, `wallscreens/tests`, `broker/tests`).
- Node harness next to `hub/tests/alerts_harness.js`, with a stubbed `BDHDisplay` and port.
- APK JVM unit tests (`audioBusy` state across talk start, replace, stop, teardown on navigation,
  conversation; `Redact.url`; ticket forwarding only to the live generation).

**End-to-end on builder.mi, through the real path.**

- The hub image's web daphne is started as `docker/entrypoint.sh` does, on
  `http://<builder LAN IP>:8000`.
- A real broker client with an install token calls the ops over the broker port.
- Headless Chrome uses `--autoplay-policy=no-user-gesture-required`, with a test shim standing
  in for the APK. The shim does the native check-in with the screen's credential and the
  browser's cookie, and forwards the ticket by `postMessage` to the top frame only.

Cases:

- enrolled kiosk signed in -> `played`;
- **enrolled guest kiosk** -> `played`;
- first enrolment -> `played` without a reload;
- an iframe page and an app-origin page also connected -> never receive `speak`;
- **stale reply**: a replayed old `spoke` and a reply after timeout -> ignored;
- **reconnect after a hub restart**: restart daphne, the page reconnects and re-sends its
  ticket -> `played`;
- busy stub -> `failed`/`busy`;
- the `sig=` scan of all output.

**On the real kiosks** (APK 1.24, MI then SP), by ear and with `/status`:

- the Test button plays;
- busy, with talk-back started from the **doorbell pop-up**, then ended;
- busy, with talk-back started from the **live camera page**, then torn down by navigating away
  (busy clears);
- busy during a voice conversation;
- the quiet text in the night window;
- the MI clip path refused at SP.

Put the MI screen watchdog in dry-run first.

## 10. Risks

- **R1.** The allowlist depends on the broker dropping `speak`/`resound`. A test covers it, and
  apps on the list lose alert speech by design.
- **R2.** A frozen page holds a call for up to `ACK_WAIT` and reports `failed`.
- **R3.** Screens read "Needs update" until APK 1.24 is on them; the APK goes first (§11).
- **R4.** The registry is per process (MCP and management commands see screens offline).
- **R5.** One volume knob per screen; the Display help says so.
- **R6.** UX ruling 3 changes alert speech on 1.24 kiosks (dropped during talk-back, held during a
  conversation). It is noted in the PR description.
- **R7.** The APK's check-in after enrolment and after each cookie change adds requests; they
  are fenced to the live page like today's check-in.

## 11. Repos and PR sequence (Option A)

| # | Repo | Change | Ships by |
|---|---|---|---|
| 1 | bdh-display | `audioBusy()` and `bdh-audio-busy` (with teardown on navigation); forward `speaker` tickets on the port; check in after enrolment and after cookie changes; `Redact.url` in every WebView log; `VERSION_CODE=38`, `VERSION_NAME=1.24` | Merge -> release `v1.24` -> `connect.ps1 upload` MI, then SP; check `:8787/status` |
| 2 | BlackDiamondHub | `feat/screen-speakers`: §3-§9, the broker caller filter and `speak` drop, the UI text, tests, the rollback rehearsal. UX reviews the screenshots. | Watchtower, both hubs; MI by ear, then SP |
| 3 | bdh-app-announcements | Count only `played`; report skips | beta MI, then SP, then stable |

No SDK, supervisor, catalog, Timers, Shuttle or SmartHQ change in v1. Order: 1, then 2, then 3.
2 without 1 is safe: screens read "Needs update".

## 12. v2 outline (Option B, not in v1)

This is screens for apps that also speak through alerts. It would need:

- SDK `occurrence` only when the caller shares one explicitly (never generated), carried in
  `alerts_push`'s field allowlist and in `speakers_announce`/`play`;
- a hub correlation table keyed by device, app and occurrence;
- a companion that plays only when the first path **definitely** failed before the speech, or
  was stopped, and is otherwise reported unconfirmed;
- before any fallback alert speech, a recheck of the alert's audience, the socket binding and
  that the same alert is still open (tested with a sign-out in between);
- the Timers and Shuttle betas, plus Shuttle's suffix regex;
- a rollout test of an unchanged app on the new runtime.

## 13. Alternatives rejected

1. **Ticket rendered into the page on `Sec-Fetch-Dest: document`** (rev 2): no `Sec-Fetch-*` on
   plain-HTTP LAN origins.
2. **Text and time dedupe** (rev 1), and **pairing in v1** (rev 2): replaced by the grant rule
   (§0).
3. **Reuse the alert channel** for targeted speech: a broadcast with no acknowledgement.
4. **Native playback in the APK** or the hub calling `:8787`: a bridge visible to app iframes, and
   an unauthenticated debug server.
5. **Re-synthesis with `/hub/api/tts/?text=`**: puts the text in the URL; the signed clip exists.
6. **Identity by IP, per-tab id, Connect id or mDNS**: none is tied to the screen's credential.
7. **Screens as `Speaker` rows**: an older image would list them and send them to `ha_media`.
8. **"All screens" now**: there is one screen per site.
9. **Following the caller's `respect_quiet_hours` for screens**: ruled out (Q1).
