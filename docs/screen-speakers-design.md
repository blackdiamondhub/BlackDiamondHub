# Wall screens as announcement speakers (design, rev 2)

Issue: blackdiamondhub/BlackDiamondHub#597. Status: design for review, no code yet.
Rev 2, 2026-12-26 PT. Base: hub `main` 27f9169, bdh-sdk 0.68.0, BDH Display 1.23 (code 37).
Rev 2 answers the reviewer's eight findings and the UX changes on rev 1 (5786eee), and
Stefan's rulings on #597:

- Q1: screens are always silent in the display's quiet hours, whatever the app asked.
- Q2: a busy screen is skipped and reported failed.
- Q3: audio only, no caption.
- Q4: the label suffix rule (§3.3).
- Q5: one volume per screen.

## 1. Goal

Every enrolled wall screen (a UniFi Connect display running the BDH Display kiosk) appears in
every app's speaker picker. An announcement sent to a screen plays the hub's speech clip on
that screen's own speaker. The caller gets an honest result for each speaker, where "played"
means the speech was confirmed to start.

## 2. How it works today

### 2.1 SDK and broker

- `bdh_sdk.speakers.list_speakers()` returns `[(id, label)]`. It is the `choices_from` of the
  speaker pickers in announcements, shuttle, smarthq and timers.
- `devices()` returns `{id, legacy_id, name, kind, caps{audio,duck,text,volume}, online}`.
- `announce(message, speakers, volume, chime, tts_engine, voice, *, detail, respect_quiet_hours)`
  returns one of:
  - the list of failed ids;
  - `"quiet"`, only when the caller set `respect_quiet_hours`;
  - with `detail=True`, a dict `{id: played|failed|unsupported|offline|quiet}`.
- `play(audio, speakers, volume, night, detail)` plays an app's own clip.
- In a container every call goes through the broker (`broker/rpc.py` `speakers_*`, grant
  `speakers`). Ids are opaque strings, and **unknown payload keys are ignored**, so a newer
  SDK can send a new keyword to an older hub safely.

### 2.2 Hub speaker layer

This is phase 1 of the parked "hub-native speakers" design, landed in #403-#413, in
`hub_settings/speakers/`:

- `inventory.py` keeps `Speaker` rows (`sonos`, `alexa`, `ha`) with `enabled` (Settings ->
  Speech -> "Offer for announcements"). `rows()` lists every enabled row.
  `label()` is `f"{name} ({TITLES.get(kind, kind)})"`.
- `announce()` runs in this order:
  1. `plan()` routes each id: `sonos` -> `sonos`, falling back to `ha_media`; `alexa` -> `alexa`;
     **any other kind -> `ha_media`**.
  2. The speech is made once (the hub synth, cached `SpeechClip`, #401).
  3. `announce_clips()` joins chime and speech into one MP3.
  4. `urls_for()` signs the LAN URLs (`clips.py`: `salted_hmac` of the hub's SECRET_KEY,
     TTL 600 s).
  5. `deliver()` runs on the speakers' own event-loop thread, inside the global `Gate`. It runs
     only the routes it knows and **silently skips any other**.
- Quiet hours (`respect_quiet_hours=True`) are checked before the speech is made, on our turn,
  and before each playback attempt (`hub/quiet_hours.py`).
- `play()` refuses at night unless `night=True` (`display.schedule`).
- The Settings -> Speech Test button calls `announce(text, [id])` and shows "Sent to the
  speaker." whenever nothing failed.

### 2.3 Screens, alerts and the kiosk

- Every hub page at least 1280 px wide opens `ws/hub/alerts/` (`hub/alerts.py`, served by the
  one web daphne that also serves the broker port) and says `hello`.
- A page whose session the kiosk app tied to an enrolled `WallScreen` is bound to that device:
  - The kiosk app's native check-in (`wallscreens.core.check_in`, with the screen's secret) runs
    on every hub page load and writes `SESSION_DEVICE` into the session.
  - `hello` with `kiosk: true` then looks it up (`screens.Screen.device`, `for_device()`).
- **Gaps for speakers:**
  - The binding is read once, at `hello`.
  - `kiosk` is the page's own claim.
  - An iframe or a second socket with the same cookie binds too.
  - App pages are on their own origin (`http://<hub>:91xx`), but cookies are not isolated by
    port, and `AllowedHostsOriginValidator` matches on host only.
- Alerts are sent to the whole group. `alerts.js` plays the alert's `sound` or
  `say(speak, sound)` (`chimes.js`, `/hub/api/tts/?text=&chime=`) at `chime_volume`. That value
  is read from the page's `bdh-saver-cfg`, which is rendered at page load and so can be stale.
  The page is silent while `BDHSaver.isNight()`, which uses the hub-sent UTC offset, not the
  kiosk's own clock. The Sun Peaks kiosk has stale tz data.
- Timers, Shuttle and Flights push `Alert(speak=...)`. Timers and Shuttle also `announce`.
  Timers repeats on purpose after 10 s (`resound`).
- The kiosk (APK 1.23 at both sites, read-only `:8787/status` on 2026-12-26 PT: Android 9,
  WebView 134) sets `setMediaPlaybackRequiresUserGesture(false)`, so page audio autoplays.
  - Talk-back is native (`TalkSession`), started by the camera app's iframe through
    `BDHDisplay.talkStart`.
  - The voice conversation is native too (`bdh-assistant` events reach the page only as they
    happen).
  - **The hub page cannot read either state reliably.** The pop-up `hold` covers only the
    doorbell pop-up, the live camera page has talk-back with no hold, and a page loaded
    mid-conversation never saw the start event.

## 3. Screen identity

### 3.1 Id and inventory

- The id is `display:<WallScreen.public_id>` (16 hex characters). It survives reboots, reloads,
  APK upgrades and IP changes, and removing the screen removes the speaker.
- **Screen speakers are not `Speaker` rows** (this is for rollback, §8). `inventory` builds a
  `ScreenRow` for each `WallScreen`, with `kind="display"`,
  `caps={"audio": True, "duck": False, "text": False, "volume": False}` and `online` from §3.2.
  It merges these with the `Speaker` rows in `rows()`, `pairs()`, `devices()`, `resolve()` and
  the Settings -> Speech table. That is one alphabetical list, not grouped by kind.
- The "Offer for announcements" switch for a screen lives in a new table,
  `ScreenSpeakerSetting(public_id CharField unique, enabled bool)`:
  - It has no foreign key, so an older image deleting a `WallScreen` never trips a constraint.
  - No row means enabled.
  - Rows for removed screens are pruned on refresh.
- Phones, desktop browsers and unenrolled kiosks are never speakers. There is no "All screens"
  entry (one screen per site); revisit with `display:all` when a site has two.

### 3.2 Who may receive a screen's audio (finding 1)

A socket is **speaker-eligible** for device D only if all of these hold. The page's claims are
the first two items; the server checks the rest.

1. Its `hello` says `audio: 1`. Only the new `alerts.js` sends it, and only when it is the top
   frame (`window.top === window`) and the kiosk bridge has `BDHDisplay.audioBusy`
   (APK 1.24+, §5.3). Pages loaded before the deploy, and kiosks older than 1.24, are therefore
   never eligible and their screen reads offline (reason `old_kiosk`).
2. Its `hello` carries a **speaker ticket**:
   - It is `signing.dumps({"d": D, "n": nonce}, salt="bdh.screen.speaker")`, with a 7-day max
     age.
   - The hub renders it into `base.html` only when the request was a top-level navigation
     (`Sec-Fetch-Dest: document`, `Sec-Fetch-Mode: navigate`) and the request's session
     carries `SESSION_DEVICE == D`.
   - Iframes (`Sec-Fetch-Dest: iframe`), `fetch()` calls and other origins never get one.
3. The websocket handshake's `Origin` equals the hub's own web origin exactly (scheme, host and
   `HUB_PORT`). App origins (`:9100`-`:9147`) fail this even though the cookie rides along.
4. The socket's session, re-read now, carries `SESSION_DEVICE == D`, and the `WallScreen`
   exists. Signed-in or guest does not matter: a kiosk in guest mode qualifies, because its
   session is still the screen's. An ordinary browser has no `SESSION_DEVICE`. A socket that
   only claims `kiosk: true` fails here.
5. It is the newest eligible socket of D (`screens.speaker_for(D)`).

Check 4 is rerun on the web loop **right before** the `speak` message is sent and again **when
the acknowledgement arrives**. If a screen was signed out, removed or re-bound in between, the
request ends `failed` (reason `gone`) and later acks are ignored.

### 3.3 Label (UX item 1)

- The label is `"{name} (Wall screen)"`, or just `"{name}"` when the name contains "screen"
  (case-insensitive). Offline adds `" - offline"`, as other speakers do today.
- Test: "Great room" -> "Great room (Wall screen)"; "Wall screen" -> "Wall screen";
  "Lobby Screen" -> "Lobby Screen"; offline -> "Great room (Wall screen) - offline".

## 4. Delivery

### 4.1 Messages (hub-internal, both ends served by the hub)

```
hub -> page  {"type": "speak", "id": <uuid4 hex>, "clip": <signed same-origin path>,
              "speech_at": <seconds where speech starts in the clip>, "volume": <0-100>,
              "start_within": <ms>, "occ": <occurrence key or null>}
hub -> page  {"type": "speak_cancel", "id": ...}
page -> hub  {"type": "spoke", "id": ..., "result": "started"|"busy"|"quiet"|"error"}
page -> hub  {"type": "spoke", "alert": <alert id>, "result": ...}   (paired alert speech, §6)
```

- `clip` is a path such as `/speech/clip/<sha>.mp3?exp=&sig=`. The page is on the hub's own
  origin, so it needs no LAN base. `ClipMiddleware` serves it without a session.
- `volume` is `display.options.value("chime_volume")`, read on the hub at send time. The page
  uses it instead of its own, possibly stale, cfg.
- `speech_at` is the chime length plus `GAP` for an announcement, and 0 for `play()` (the
  requested audio is "the speech").

### 4.2 Acknowledgement means the speech started (finding 5)

- The page answers `started` once the audio element is playing **and**
  `currentTime >= speech_at`. A chime that played before an error is `error`, not `started`.
- `started` -> `played`. Nothing else is `played`.
- No eligible socket -> `offline`. Nothing is sent.
- Sent but no `started` -> `failed`, with reason `busy`, `error` or `timeout`. A `quiet` answer
  -> `quiet` (§5.1).
- **No late start.**
  - The page drops a request it hasn't started within `start_within` of receiving it (the
    hub's deadline minus 1 s, measured on the page's own monotonic clock).
  - On timeout the hub also sends `speak_cancel`, and the page stops that clip at once.
  - An ack that arrives after the hub's timeout is ignored and logged at debug.
- The deadline is `ACK_WAIT = 4 s + speech_at`.

### 4.3 Event loops (finding 6)

`deliver()` runs on the speakers' loop thread, while `AlertConsumer` and the channel layer run
on the web daphne's loop (`alerts._loop`). Each request works like this:

1. The speakers' side calls `asyncio.run_coroutine_threadsafe(screen_speak(req), alerts._loop)`
   and awaits it with `asyncio.wrap_future`, bounded by the call's deadline.
2. `screen_speak` runs **on the web loop**. It:
   - rechecks eligibility (§3.2, check 4) and quiet (§5.1);
   - creates the future on the web loop and **registers it in `_pending[id]` (with the target
     channel) before** `layer.send(channel, {"type": "hub.speak", ...})`;
   - then waits `asyncio.wait_for(future, ACK_WAIT)`.
3. `AlertConsumer.receive_json` (web loop) resolves `_pending[id]` only if `self.channel_name`
   is the registered channel and the recheck passes.
4. Cleanup always runs in a `finally` on the web loop. It pops `_pending[id]`, and on a timeout
   or cancellation it sends `speak_cancel`:
   - **Timeout:** `failed`/`timeout`.
   - **Cancellation:** if the speakers' side gives up (`CALL_TIMEOUT`), cancelling the
     concurrent future cancels the task, and the `finally` still runs.
   - **Disconnect:** `AlertConsumer.disconnect` resolves every `_pending` entry on its channel
     as `gone` -> `failed`.
5. `_pending` is bounded at 64. A full table answers `failed`/`busy_hub`.

If `alerts._loop` is missing or closed (no page has ever connected), the result is `offline`.
The registry is in memory in the web process; the broker and app ports are in that same
process. Any other process (MCP, management commands) sees every screen as `offline` (§10 R4).

### 4.4 Signed URLs and logs (finding 1)

- Clip URLs are signed with each hub's own `SECRET_KEY` (`salted_hmac`, unchanged).
  - **Test:** a path signed under one `SECRET_KEY` is refused (403) under another
    (`override_settings`).
  - **Deploy check:** a speak clip path from MI, requested at SP, returns 403. Clip keys are
    content hashes, so SP may hold the same key and only the signature can refuse it. That
    proves the two sites' keys differ without reading either.
- Clip URLs are kept out of logs:
  - The hub logs the request id and the first 12 characters of the clip key, never the path or
    `sig`.
  - The page never writes a clip path to the console (the APK copies console lines into its
    debug log).
  - The web daphne runs without `--access-log` (`docker/entrypoint.sh`).
  - The builder.mi end-to-end test (§9) captures the container's stdout and stderr and the hub
    log, and fails if `sig=` appears.

## 5. Behaviour

### 5.1 Quiet hours (Q1 ruled: always silent; finding 4)

**Window.** A screen's quiet hours are the display's night window (Settings -> Display ->
"Dark overnight"), evaluated in the hub's time zone (`bdh_sdk.location.tzinfo()`, the same
zone `display.schedule` and `hub.quiet_hours` use). With Dark overnight switched off, screens
have no quiet window, the same as pop-up chimes today. This differs from `hub.quiet_hours`,
which falls back to 22:00-07:00 for pushes. Screens follow the display's own setting, which is
what the UX wording points to.

**Time zones.** Mercer Island is America/Los_Angeles. Sun Peaks uses the hub's zone from
Settings -> General, which follows BC's permanent UTC-7 from 2026-11-01 with the hub's current
zoneinfo. The kiosk's clock and zone are never used: the hub decides, and the page's own check
uses the hub-sent offset (`saver.js`). Tests run both zones at fixed instants, including an SP
instant after 2026-11-01.

**Checks.** The screen is quiet if any of these says night:

1. at `plan()`;
2. on our `Gate` turn (`still_allowed`);
3. on the web loop just before `speak` is sent (a closure over the window and zone, no
   database);
4. on the page before it starts (`BDHSaver.isNight()`), which answers `quiet`.

**Boundaries.**

- Night beginning after the speech started: the speech finishes, `played`.
- Night beginning between send and start: the page answers `quiet`, `quiet`.
- Night ending during a call: the first "quiet" stands, with no retry.

**Results.** The rules below apply whatever the caller passed as `respect_quiet_hours`:

- `detail=True`: `quiet` for the screen.
- A quiet screen is **never a failure**. It is never in the failed list and never counts toward
  "failed on every speaker".
- Single target, a quiet screen, with `respect_quiet_hours=True`: `"quiet"` (existing contract).
- Single target, a quiet screen, without it: `[]`. Old callers never get the `"quiet"` string
  they didn't opt into. The hub log records `quiet`, and apps that need to tell use `detail`.
- Mixed targets:
  - Sonos played + screen quiet -> `[]`.
  - Sonos failed + screen quiet -> `[sonos_id]` (returned, not raised).
  - Every id quiet, with `respect_quiet_hours=True` -> `"quiet"`.
  - Every id quiet, without it -> `[]`.
- `AnnounceError("failed on every speaker")` is raised only when every non-quiet id failed and
  there was at least one.
- **`play(night=True)` does not override screens.** Screens are `quiet` at night, while other
  speakers play as before. `play()` without `night` at night still refuses the whole call.

**Volume 0.** If `chime_volume` (read on the hub at plan time) is 0, the screen is `unsupported`
with reason `volume_0`, and nothing is sent. Because `speak` carries the hub's volume, a stale
page cfg can't play at the old level or stay silent when it shouldn't.

**Wording.**

- Settings -> Speech shows "Not played: {label} stays quiet overnight (Settings -> Display ->
  Dark overnight)." It never says "Sent" for a quiet or skipped screen (§7.1).
- Settings -> Display, Pop-up chime help gets: "Also sets how loud announcements play on this
  screen. 0 turns them off." (UX item 6).

### 5.2 Volume

There is one volume per screen (Q5): the Pop-up chime volume (`caps.volume` false). An app's
`volume` and the hub's Max app volume apply to other speakers only.

### 5.3 Busy: talk-back or a voice conversation (Q2 ruled: skip, failed; finding 3)

**APK 1.24** (code 38) adds:

- `@JavascriptInterface String audioBusy()`, which returns `{"talk": bool, "conversation": bool}`
  from the native state (`talk != null` and running; `conversation`).
- A `bdh-audio-busy` window event, `{talk, conversation}`, dispatched to the main frame
  whenever either changes. The change points are `talkStart`, `stopTalk`, the conversation
  start, and `endAssistant`/conversation end.
- It is read-only. App iframes can see the bridge, but reading this reveals nothing they
  couldn't already infer, and it cannot change anything.
- Native unit test: the state across talk start, replace, stop and conversation start/end.

The wake-word listener is not "busy", and neither is a listen hold.

**Page rules** (`chimes.js`, which owns all page audio):

- On receiving `speak`: if `audioBusy()` reports busy -> answer `busy`, play nothing.
- Just before `play()` (after the clip has loaded): check again. Busy while loading -> abort the
  load, `busy`.
- During playback, on a `bdh-audio-busy` event:
  - before `speech_at` -> stop, `busy` (`failed`);
  - after `started` was sent -> stop at once, and the result stays `played`. The speech did
    start; we stop so the doorbell mic and the assistant don't hear it.
- **Paired alerts stay silent.** While busy, `chimes.say()` (alert speech) and the chime of a
  speaking alert don't play. The pop-up still shows. This is a change from today: a spoken
  alert no longer plays into an open doorbell mic, on every display-sized page that runs
  `chimes.js` (with or without the bridge, on kiosks that have it). If the alert carries an
  occurrence and the page is speaker-eligible, it reports `spoke`/`busy` for it (§6), so the
  paired announce ends `failed`/`busy` without sending anything.

### 5.4 Other cases

| Case | Behaviour |
|---|---|
| Pop-up or live camera page open, no talk-back | Plays over it. No ducking (`caps.duck` false): an app iframe is another origin. |
| Screensaver | Plays behind it, does not wake it, draws nothing (Q3: audio only). |
| Guest mode | Eligible (§3.2). No pop-up is shown, so the alert audience rules don't apply. The admin's per-speaker switch turns a screen off for every app. |
| Offline / asleep | No eligible socket -> `offline`, nothing sent. A frozen page -> `failed`/`timeout`. The backlight is only off at night, when screens are quiet anyway. |
| Two screens | Parallel jobs in one `deliver()`; each answers for itself. |
| Chime | The joined chime + speech MP3 Sonos plays. `chime=None` or `"none"` means none (announce semantics). `speech_at` makes the ack wait for the speech. |
| Order | Screens join the global `Gate`. |
| `play()` | The same route. `speech_at=0`, so the ack means the requested audio started. |

## 6. One occurrence, spoken once (finding 2)

A text-and-time dedupe is gone. A paired alert and announcement are correlated by an
**occurrence**.

**SDK 0.69.0:**

- `Alert.occurrence: str` is new, defaulting to a fresh `uuid4().hex` per `Alert`.
- `speakers.announce(..., occurrence: str | None = None)` and `speakers.play(..., occurrence=None)`
  are new. When the value is None, the SDK makes a fresh one per call.
- An app that does both passes the same value:
  `a = Alert(...); alerts.push(a); speakers.announce(..., occurrence=a.occurrence)`.
- Each intentional repeat (Timers' 10 s `resound`) is a new `Alert` and so a new occurrence. It
  plays again.
- The broker validates the value (`^[A-Za-z0-9_-]{1,64}$`) and namespaces it as
  `"<app_id>:<occ>"` from the install, so apps can't collide or forge each other's.
- Older hubs ignore the key (§2.1).

**Hub (web loop): `_occurrences[(device, key)]`.** Each entry holds
`{owner: "announce"|"alert", state: pending|started|busy|failed}`. Entries are kept 120 s,
capped at 256, and only for speaker-eligible sockets.

- The first path to reach a device for an occurrence owns it.
- An announce that finds the alert owning it waits for that outcome, bounded by its own
  deadline:
  - `started` -> `played`, nothing sent;
  - `busy` -> `failed`/`busy`, nothing sent;
  - `failed`/`error` or no answer -> it sends its own `speak`. The companion path counts as
    delivered only if the speech actually started.
- An alert that finds an announce owning it is forwarded **without `speak`** (a silent pop-up).
  If that announce ends `failed`/`error`, the hub sends `{"type": "alert_say", "id"}` so the
  page speaks the alert after all, if the pop-up is still open.
- Alert speech on an eligible socket reports `{"type": "spoke", "alert": id, "result"}` with the
  same started/busy/quiet/error meaning, checked against that socket's delivered alert ids.

**Apps on an older SDK** (no occurrence) can't be correlated. The hub keeps a sticky set of apps
that speak through alerts:

- It is seeded with `timers`, `shuttle` and `flights`.
- Any app that pushes an `Alert` with `speak` is added, persisted as a hub setting.

An uncorrelated announce from those apps to a screen is `unsupported` (reason
`app_speaks_alerts`), because their alert already speaks on every screen. Every other app's
uncorrelated announce plays. That rule is deterministic, with no timing guess. Timers and
Shuttle move to 0.69 in this rollout (§11), and from then on they are correlated.

## 7. UI and app changes (UX items)

### 7.1 Settings -> Speech

**Test button.** It calls the hub backend's
`announce(text, [id], detail=True, reasons=out)`. `reasons` is a hub-only output dict
`{id: reason}`; the SDK and broker don't carry it. The same reasons appear in the log line,
for example `display:3fa2...=display:failed(busy)`. Each result shows its own text:

| Result | Text | Colour |
|---|---|---|
| played | "Played on {label}." | ok |
| offline | "{label} is offline. Check that the screen is on and showing the hub." | error |
| offline, reason `old_kiosk` | "{label} needs BDH Display 1.24 or later." (proposed; UX to confirm) | error |
| quiet | "Not played: {label} stays quiet overnight (Settings -> Display -> Dark overnight)." | neutral |
| unsupported, `volume_0` | "Not played: {label} has Pop-up chime volume at 0 (Settings -> Display)." | neutral |
| unsupported, `switched_off` | "Not played: {label} is switched off for announcements." | neutral |
| failed, `busy` | "Not played: {label} was busy with the doorbell or the voice assistant. Try again in a moment." | neutral |
| failed, `timeout`/`error`/`gone` | "Sent, but {label} didn't confirm it played." | error |

Other speakers keep their wording, mapped through the same table. "Sent to the speaker." is
removed.

**Speakers card note** (UX text):

> Sonos rooms play the chime and the message together and lower the music while it plays.
> Alexa speaks the message itself. Wall screens play it through the screen's own speaker at
> its Pop-up chime volume (Settings → Display). They stay quiet overnight and skip it while
> the doorbell talk-back or the voice assistant is in use. Other Home Assistant players that
> can announce play through Home Assistant. Switch off anything apps shouldn't offer (TVs,
> cars, groups): apps won't show it and it never plays.

**Table.**

- "Apps may use either id" is dropped.
- Kind: "Wall screen" (and "Sonos", "Alexa", "Home Assistant").
- Can, in plain words:
  - screens: "Plays audio";
  - Sonos: "Plays audio, lowers music";
  - Alexa: "Speaks text";
  - HA players: "Plays audio".
- Status: the existing dot plus "Online"/"Offline".
- Under Max app volume: "Doesn't apply to wall screens; they use their Pop-up chime volume."

### 7.2 Settings -> Display

The Pop-up chime help gets: "Also sets how loud announcements play on this screen. 0 turns them
off."

### 7.3 Apps

- **Announcements** (`buttons.py:219-224`): it calls `announce(detail=True)` and counts only
  `played`. Skips are reported separately ("Announced on 1 speaker; Wall screen is quiet
  overnight." `unsupported` -> "{label} skipped"). "{n} didn't respond" is kept for
  `failed` + `offline` only.
- **Shuttle** (`shuttle.js:183`): after removing `" - offline"`, it strips any kind suffix with
  `/ \([^)]*\)$/` instead of `(Sonos|Alexa)`. It also passes the occurrence of its paired
  `Alert`.
- **Timers:** it passes each alert's occurrence to its `announce`. Each repeat makes a new
  `Alert`, so a new occurrence.
- **SmartHQ:** no change. "If none is picked, nothing is spoken" stays true.

## 8. Rollback (finding 7)

- Screen speakers are synthesised from `WallScreen`, and their switch is in a new table, so an
  older hub image sees **no screen speakers at all**:
  - Nothing new goes into `Speaker` and there is no `Speaker.KINDS` change.
  - `list_speakers()` doesn't offer screens.
  - `resolve("display:...")` -> `failed`.
  - Its `plan()` never sees `kind="display"`, so it never sends a screen to `ha_media`.
- **App selections are not deleted.** `inventory.native_settings()` keeps ids it doesn't know.
  The broker never rewrites app settings. An app's saved pick survives until an admin re-saves
  that app's settings form, and the rehearsal checks this per app.
- The new migration only adds `ScreenSpeakerSetting` (no foreign key). An older image ignores
  the table and the extra `django_migrations` row. Rolling forward re-reads them unchanged.
- **Rehearsal on builder.mi, before the hub PR merges**, on a populated database (Postgres,
  seeded with two `WallScreen`s, Sonos/Alexa/HA `Speaker` rows, one screen switched off, and
  app settings for all four picker apps containing `display:` ids):
  1. New image: migrate; check the list, test and announce.
  2. Old image `sha-27f9169`: start; check that the pickers lack screens, that announce to
     a `display:` id returns `failed` with no exception, that the app settings rows are
     byte-identical, and that enrolling and removing a screen works.
  3. New image again: check that screens are back, switches are preserved and settings are
     identical.
  4. The rehearsal script lives in `scripts/rehearse_screen_speakers_rollback.sh`, and its log
     goes into the PR description.

## 9. Tests (finding 8)

### 9.1 Class of bug: a speaker the inventory offers is mishandled by announce

1. **Per-kind route table.** A table-driven test over every kind the inventory can produce
   (`Speaker.KINDS` plus `display`) and each relevant row state. It asserts the **intended
   route and target**, with every sender mocked so that only the expected one is called, with
   the expected target:

   | Kind and state | Route | Target |
   |---|---|---|
   | sonos with `audio_clip` and address | `sonos` | the address |
   | sonos without audio_clip, with an online HA entity | `ha_media` | that entity (the fallback) |
   | sonos with an offline HA entity | `offline` | none |
   | sonos with address only | `unsupported` | none |
   | alexa | `alexa` | the entity |
   | ha | `ha_media` | the entity |
   | display, eligible | `display` | the device's eligible channel |
   | display, no eligible socket | `offline` | none |
   | display, switched off | `unsupported`/`switched_off` | none |
   | display, volume 0 | `unsupported`/`volume_0` | none |

2. **Unknown kinds fail explicitly.** A row of an unknown kind -> `failed` (`unknown_kind`), and
   no sender is called. `plan()` loses its catch-all `else -> ha_media`.
3. **The route set matches.** `deliver()`'s route table equals the set of routes `plan()` can
   emit; adding one without the other fails.
4. **One status per id.** `announce(detail=True)` returns exactly one valid status for every
   requested id, across all the rows above, in single and mixed calls.

### 9.2 Regression cases

**Eligibility:**

- an iframe hello;
- a hello without `audio`;
- an app-origin `Origin`;
- `kiosk: true` without `SESSION_DEVICE`;
- a forged, expired or other-device ticket;
- an ordinary guest browser;
- these must be **not eligible**;
- an enrolled kiosk in guest mode **is** eligible.

**Rechecks:** sign-out, removal or re-binding between send and ack -> `failed`/`gone`, and the
late ack is ignored.

**Acks:**

- an ack from another socket is ignored;
- an ack after the timeout is ignored and nothing plays late (the page harness checks
  `start_within`);
- `speak_cancel` stops playback.

**Loop handoff:**

- the future is registered before the send;
- it is resolved on the web loop;
- `_pending` is empty after timeout, cancellation and disconnect;
- a full table -> `failed`;
- no web loop -> `offline`.

**Start semantics:** the chime plays and then an error -> `failed`; the ack is sent only past
`speech_at`; `play()` acks at 0.

**Quiet:**

- every check point;
- the boundary crossings;
- MI and SP zones at fixed instants;
- Dark overnight off -> never quiet;
- the single and mixed result shapes in §5.1, with and without `respect_quiet_hours`;
- `play(night=True)` -> the screen is `quiet` while Sonos plays.

**Volume:** 0 -> `unsupported`/`volume_0`, with nothing sent; the volume in `speak` follows a
setting change without a page reload.

**Busy:**

- busy at receipt, while loading, and during the chime -> `busy`;
- busy after the start -> stopped, still `played`;
- a paired alert while busy is silent and its announce -> `failed`/`busy` without a send.

**Occurrence:**

- alert first then announce, `started` -> one playback, `played`;
- announce first then alert -> a silent pop-up;
- the owner fails with `error` -> the companion plays (both orders, including `alert_say`);
- a Timers-style repeat with a new occurrence 10 s later plays again;
- the same occurrence from two apps is two keys;
- an uncorrelated announce from `timers` -> `unsupported`/`app_speaks_alerts`;
- an uncorrelated announce from `announcements` plays.

**Signing and logs:** a cross-`SECRET_KEY` path -> 403; no `sig=` in captured logs.

**Labels:** the §3.3 cases. **Test view:** every row of the §7.1 table. **Rollback:** the §8
rehearsal.

### 9.3 Where they run

- Django tests: `hub_settings/test_speakers.py`, `hub/tests/test_alerts.py`,
  `wallscreens/tests`, `broker/tests`.
- Node harness tests next to `hub/tests/alerts_harness.js`, with a stubbed `BDHDisplay`.
- APK unit tests (plain JVM `test/`).
- **End-to-end on builder.mi, through the real path.** It starts the hub image's web daphne
  exactly as `docker/entrypoint.sh` does (broker port + web port), then:
  1. A rig enrols a screen and checks in.
  2. Headless Chrome loads the hub page top-level with an injected `BDHDisplay` stub
     (`audioBusy`, `screenId`) and `--autoplay-policy=no-user-gesture-required`.
  3. A test client calls `speakers.announce` **over the broker port** with an install token.
  4. The test asserts `played` with `detail=True`, and that the page played the clip once.
  5. It repeats with the stub reporting busy (-> `failed`), and with an iframe and an
     app-origin page also connected (they never receive `speak`).
  6. It captures stdout/stderr for the `sig=` check.
- `hub_smoke` and `bdh_sdk.lint` stay unchanged; CI runs the full suites.

## 10. Risks

- **R1.** The kiosk bridge is visible to app iframes. `audioBusy()` is read-only, and nothing
  added to the bridge can play, sign or reach the socket.
- **R2.** A frozen page holds a call for up to `ACK_WAIT` (about 4-7 s) and reports `failed`.
- **R3.** Pages and kiosks not yet updated read `offline` until they reload or get APK 1.24.
  That is intended, but the Test view's `old_kiosk` text has to make it clear.
- **R4.** The registry is per process. Announcing from MCP or a management command sees screens
  `offline`. Nothing does that today.
- **R5.** One knob per screen (Q5): turning pop-ups down also turns announcements down. The
  Display help text says so.
- **R6.** The sticky "speaks through alerts" set is seeded by hand. A new app whose first
  announce comes before its first spoken alert could speak twice once, until it moves to 0.69
  occurrences.
- **R7.** Alert speech going silent during talk-back is a behaviour change for every spoken
  alert. It is intended (it keeps the mic clean), and noted in the PR description.

## 11. Repos and PR sequence

| # | Repo | Change | Ships by |
|---|---|---|---|
| 1 | bdh-display | `audioBusy()` + `bdh-audio-busy`; `VERSION_CODE=38`, `VERSION_NAME=1.24` | Merge -> release `v1.24` -> `connect.ps1 upload` MI, then SP; verify `:8787/status` version |
| 2 | bdh-sdk | `Alert.occurrence`, the `occurrence` keyword on `announce`/`play`, docs for the `display` kind; `0.69.0b1`, then `0.69.0` | release -> supervisor runtime pin (`hub-api-2-beta`, then `hub-api-2` for the final) -> catalog rebuild |
| 3 | BlackDiamondHub | `feat/screen-speakers`: everything in §3-§9, pinned to bdh-sdk `0.69.0` (final only). The rollback rehearsal runs before merge. UX reviews the Speech and Display screenshots. | Watchtower, both hubs; check MI by ear, then SP |
| 4 | bdh-app-timers | Pair occurrences; `requires_sdk >=0.69` | beta MI, then SP, then stable |
| 5 | bdh-app-shuttle | Label suffix regex; pair occurrences | beta, then stable |
| 6 | bdh-app-announcements | Count only `played`; report skips | beta, then stable |

- Order: 1 and 2 first (independent), then 3, then 4-6.
- Until 4 and 5 ship, the `app_speaks_alerts` rule keeps Timers and Shuttle from double speech
  on screens.
- No supervisor code change and no SmartHQ change. The catalog changes only through the normal
  app releases.

**Checks after deploy, MI then SP:**

- Settings -> Speech lists "Wall screen" (Online).
- The Test button reads "Played on Wall screen." and is heard on the real kiosk.
- An Announcements button aimed at the screen plays once and reports it.
- A Timers timer with the screen picked speaks once per repeat.
- During talk-back the Test button reads the busy text and nothing is heard on the doorbell.
- During the night window the quiet text shows.
- A clip path from MI is refused at SP (§4.4).
- Put the MI screen watchdog in dry-run before any check that reloads the screen.

## 12. Alternatives rejected

1. **Reuse the alert channel** for targeted speech: it is a broadcast with pop-up UI and audience
   rules, and has no acknowledgement.
2. **Native playback in the APK** (a bridge `playClip`, or the hub calling `:8787`): the bridge is
   visible to app iframes, and `:8787` is an unauthenticated debug server. WebView playback
   already works. 1.24 only adds a read-only state getter.
3. **The page re-synthesises with `/hub/api/tts/?text=`**: it puts the message in the URL and
   depends on the session. The signed clip already exists.
4. **Identity by IP, per-tab screen id, Connect device id or mDNS**: none is tied to the
   enrolled screen's secret.
5. **Text + time dedupe** (rev 1): it suppresses intentional repeats and can't tell whether the
   other path really spoke.
6. **Screens as `Speaker` rows with a new kind** (rev 1): an older image would list them and send
   them to `ha_media`.
7. **"All screens" now**: there is one screen per site.
8. **The full driver-class refactor first**: the capability model already exists.
9. **Follow the caller's `respect_quiet_hours` for screens**: Stefan ruled against it (Q1).
