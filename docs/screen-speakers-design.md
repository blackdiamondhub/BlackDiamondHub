# Wall screens as announcement speakers (design)

Issue: blackdiamondhub/BlackDiamondHub#597. Status: design for review, no code yet.
Written 2026-12-26 PT against hub `main` 27f9169, bdh-sdk 0.68.0, BDH Display 1.23.

## 1. Goal

Every enrolled wall screen (UniFi Connect display running the BDH Display kiosk) is a speaker
in every app's speaker picker. An announcement sent to a screen plays the hub's speech clip
(chime + speech, the same MP3 Sonos plays) on that screen's own speaker, and the caller gets
an honest per-speaker result.

Today an app whose admin picked no Sonos/Alexa speaker speaks nowhere (e.g. SmartHQ's
"Announce on": "If none is picked, nothing is spoken"), even though the screen already plays
pop-up chimes and spoken alerts.

## 2. How it works today

### 2.1 SDK

- `bdh_sdk.speakers.list_speakers()` -> `[(id, "Name (Sonos)")]`, the `choices_from` of every
  speaker picker (announcements, shuttle, smarthq, timers).
- `devices()` -> dicts `{id, legacy_id, name, kind, caps{audio,duck,text,volume}, online}`.
- `announce(message, speakers, volume, chime, tts_engine, voice, *, detail, respect_quiet_hours)`:
  returns failed ids, `"quiet"`, or with `detail=True` `{id: played|failed|unsupported|offline|quiet}`.
- `play(audio, speakers, ...)`: an app's own clip, audio-capable speakers only.
- In a container every call goes to the broker (`speakers.list|devices|announce|play|tts`,
  grant `speakers`). Ids are opaque strings to the SDK and the broker (`broker/rpc.py`
  `speakers_*` only checks they are strings).

### 2.2 Hub speaker layer (already the "hub-native speakers" design, phase 1, #403-#413)

The design parked in November ("hub owns announce, pluggable speaker drivers with
capabilities") has landed: `hub_settings/speakers/` is `bdh_sdk.speakers`' backend.

- `inventory.py` keeps `Speaker` rows: `native_id` (`sonos:<uid>`, `alexa:<inst>:<entity>`,
  `ha:<inst>:<entity>`), `kind`, `driver`, `caps`, `online`, `enabled` (the admin's
  "Offer for announcements" switch on Settings -> Speech). `pairs()`/`devices()` feed the SDK.
- `__init__.py` `HubSpeakers.announce`: resolve ids -> `plan()` (a `Job` with a `route` per
  playable id, a final status for the rest) -> make speech once (`ha_tts_audio`, which uses the
  hub synth: Azure/Google, cached `SpeechClip`, #401) -> `announce_clips()` joins chime + speech
  into one MP3 stored as a `SpeechClip` -> `urls_for()` builds signed LAN URLs
  (`/speech/clip/<sha>.mp3?exp=&sig=`, `clips.py`, served by `ClipMiddleware` with no session)
  -> `deliver()` sends all jobs in parallel on the speakers loop, inside the global `Gate`
  (one announcement at a time, held for the clip's length).
- Quiet hours: `respect_quiet_hours=True` -> `quiet` per speaker, checked before speech and
  again right before each play (`hub/quiet_hours.py`: the display night window if on, else
  22:00-07:00).
- The bdh-app-speakers app (Sonos/HA control UI) is separate and not on this path.

### 2.3 Screens today

- Every hub page on a display-sized screen opens `ws/hub/alerts/` (`hub/alerts.py`,
  `hub/static/hub/alerts.js`). It says `hello` and gets a signed per-tab screen id
  (`hub/screens.py`, in memory). A kiosk page whose session the kiosk app tied to an enrolled
  `WallScreen` (check-in, `wallscreens`) is marked with that screen's `public_id`
  (`Screen.device`; `screens.for_device(public_id)`).
- Alerts go to the whole group; `alerts.js` shows one pop-up and plays its sound through
  `chimes.js`: `BDHChimes.play(id)` or `BDHChimes.say(text, chime)`, which fetches
  `/hub/api/tts/?text=&chime=` (the same joined MP3 via `screen_audio`). Volume is
  Settings -> Display -> "Pop-up chime" (`chime_volume`, default 70). It is silent while
  `BDHSaver.isNight()` (the display's "Dark overnight" window).
- Timers, Shuttle and Flights already push `Alert(speak=...)`, so every screen speaks their
  text today, in addition to whatever speakers the admin picked.
- The kiosk (bdh-display 1.23, both sites; read-only `:8787/status` check on 2026-12-26 PT:
  Android 9, WebView 134.0.6972.0, `remote_signin: true`) sets
  `setMediaPlaybackRequiresUserGesture(false)`, so page audio autoplays; `onPause` keeps the
  WebView running (no `pauseTimers`). This is how chimes and spoken alerts play now.

## 3. Screen identity

**Decision: a screen speaker is an enrolled `WallScreen`, id `display:<WallScreen.public_id>`.**

- `public_id` survives reboots, page reloads, APK upgrades and IP changes; it is what the kiosk
  proves with its secret on every check-in. Removing the screen (Settings -> Wall screens)
  removes the speaker.
- Online = a live alerts socket bound to that device right now (`screens.for_device`). The
  registry lives in the web daphne, which also serves the broker port, so announce sees it.
- Not used: the per-tab screen id (changes every tab/page session; any browser has one), the
  page heartbeat (`/display/api/heartbeats/`, keyed by IP, any browser), mDNS (it is how the
  kiosk finds the hub, not how the hub names the screen), UniFi Connect device ids (only the
  unifi_screens app knows them, and a non-UniFi kiosk would have none).
- Unenrolled kiosks, phones and desktop browsers are never speakers. Both sites' screens are
  enrolled today.

**"All screens at this site": not now.** Each site has one screen, so it would duplicate the
single entry. Its only value is picking up screens enrolled later; revisit (`display:all`,
resolved at announce time) when a site gets a second screen.

## 4. Delivery

**Decision: a new `speak` message on the existing `ws/hub/alerts/` socket, sent to that one
screen's newest page, carrying a signed same-origin clip path; the page plays it with
`HTMLAudioElement` and acknowledges on the same socket. No APK change.**

### 4.1 Hub side

1. `inventory.refresh()` gains `_refresh_displays()`: one `Speaker` row per `WallScreen`
   (`kind="display"`, `driver="display"`, `native_id="display:<public_id>"`, `name` =
   the screen's name, `caps={"audio": True, "duck": False, "text": False, "volume": False}`).
   Rows for removed screens are deleted (`wallscreens.core.remove` also deletes it at once).
   `online` is refreshed from `screens.for_device` on refresh, on the alerts socket's
   connect/disconnect hooks (`_wall_connected`/`_wall_seen`, which exist) and at plan time.
2. `plan()`: `kind == "display"` -> `UNSUPPORTED` if disabled (existing rule) or the screen's
   Pop-up chime volume is 0; `QUIET` during the display night window (`night_now()`, §5.1);
   `OFFLINE` with no live page; else a `Job(route="display")`.
3. `urls_for()`: display jobs get the signed clip **path** (`clips.path(...)`), not a LAN base: the page
   is on the hub's own origin, so no `speech_lan_base` question.
4. `deliver()`: `_display_play(job)` sends
   `{"type": "speak", "id": <uuid>, "clips": [[path, seconds], ...], "say": <sha256 of the
   normalised text>}` with `alerts.send_to(channel, ...)` to `screens.for_device(public_id)`,
   registers a future under `id`, and waits up to `ACK_WAIT = 6 s` for the page's answer.
5. `AlertConsumer.receive_json` accepts `{"type": "spoke", "id", "result"}` and resolves the
   future **only if this socket is the channel the request was sent to**. Results:
   `playing` or `duplicate` -> `PLAYED`; `busy`, `error`, no answer -> `FAILED` (sent, not
   confirmed; never retried, like Sonos). The future registry is bounded and entries expire.
6. `speakers.play` (an app's own clip) uses the same route; its existing night refusal applies.

### 4.2 Page side (`alerts.js`, `chimes.js`)

- `alerts.js` handles `speak` in the top-level page only (`window.top === window`, like
  `wall_signin`), validates each path (`/speech/clip/<64 hex>.(mp3|wav)?exp=<int>&sig=<hex>`)
  and calls `BDHChimes.clips(paths, sayHash)`.
- `chimes.js` plays the paths in order at the Pop-up chime volume and answers `playing` on the
  first `playing` event, `error` on a media error or a refused `play()`.
- **No double speech.** Timers/Shuttle may push `Alert(speak=X)` and announce `X` on the same
  screen. `chimes.js` keeps the hash and time of the last thing it said; a second request with
  the same text within 20 s (either order) is skipped and answered `duplicate`. Alert `say()`
  goes through the same check.
- **Busy** (answer `busy`, nothing plays): the doorbell pop-up is held for talk-back (the mic
  is open to the visitor) or a voice-assistant conversation is on (`talking`: the assistant
  would hear the clip as the user, and its reply would talk over it).

### 4.3 Autoplay and the APK

The WebView already autoplays (`setMediaPlaybackRequiresUserGesture(false)`) and plays chimes
and spoken alerts this way on both screens. Clips are 24 kHz mono MP3, which Android 9
WebView 134 plays. **No APK change, no version bump.** The engineer still confirms audibly on
the MI screen before SP (the risk is the screensaver or a backgrounded WebView, §8).

## 5. Behaviour

| Case | Result |
|---|---|
| 5.1 Night | Screens are silent in the display's "Dark overnight" window, as pop-up chimes are today: status `quiet` whatever the caller asked (not a failure; `"quiet"` when every speaker was a quiet screen and the caller asked to respect quiet hours, else not counted in the failed list). Other speakers keep today's `respect_quiet_hours` rule. |
| 5.2 Volume | The screen's own Pop-up chime volume (Settings -> Display), the same as alerts. `caps.volume` is false: an app's `volume` applies to Sonos only, as for Alexa today. |
| 5.3 Pop-up open | Plays over it; the pop-up stays. No ducking (`caps.duck` false): an embedded live view is another origin's iframe the page can't turn down. Talk-back held: `busy`. |
| 5.4 Camera live page | Plays over it (no ducking). |
| 5.5 Screensaver | Plays behind the saver; does not wake it and draws nothing (audio only, like Sonos). Whether to show a caption is a ux question (§10). |
| 5.6 Guest mode | No filtering: a screen is a speaker in the room, like the Sonos next to it, and the admin chose it in the app's settings. The per-speaker "Offer for announcements" switch turns a screen off for every app. No pop-up is shown, so the alert audience rules (#469) don't apply. |
| 5.7 Offline / asleep | No live page -> `offline`, nothing sent. Page alive but frozen or the clip fails -> `failed` after 6 s. Backlight off happens only at night (`display/connect.py`), when screens are quiet anyway. |
| 5.8 Two screens | Each is a job in the same parallel `deliver()`; each answers for itself. |
| 5.9 Chime | The joined chime + speech MP3 from `announce_clips`, exactly what Sonos plays; `chime=None` or `"none"` speaks without one (announce semantics, not the alert default). |
| 5.10 Order | The global `Gate` already serialises announcements and holds for the clip length; screens join it. |

`detail=True` therefore yields `played | failed | unsupported | offline | quiet` for a screen,
the existing set; no new status (`busy` is logged as the reason for `failed`).

## 6. Fit with the hub-native speakers design

It is a driver, not a refactor. The driver/capabilities model exists (`Speaker.kind`/`driver`/
`caps`, `plan()` routes, `deliver()` fan-out), so a `display` kind is one more route plus an
inventory source. Nothing else in the parked design is needed first. Two small tidy-ups ride
along because the class-of-bug test needs them: `deliver()` uses an explicit route table and
fails loudly on an unknown route (today `deliver()` silently skips a route it doesn't know,
and `plan()` sends any unknown kind down the `ha_media` route), and `TITLES` gains `display`.

## 7. Contract

- **Id**: `display:<public_id>` (16 hex). Matches the patterns apps already accept (Timers'
  `^[a-z][a-z0-9_]*:\S+$`; Shuttle and Announcements check against `list_speakers`).
- **Label**: `"<screen name> (Wall screen)"`, `" - offline"` as today. ux to confirm (§10).
- **devices()**: `kind: "display"`, `caps {audio: true, duck: false, text: false, volume: false}`.
- **Hub model**: `Speaker.KINDS` gains `("display", "Wall screen")` (choices only; an
  `AlterField` migration, no data change; for rollback see Risk R3).
- **SDK**: no code change is required; the broker and SDK pass ids through. A docs-only PR
  adds `display` to the `devices()` kind list and the module docstring, released with the next
  SDK version (no beta needed for docs). No app change, no app release.
- **Websocket** (hub-internal, hub serves both ends): `speak` hub -> page, `spoke` page -> hub.
- **Backward compatibility**: old apps see one more entry in their picker and pass its id back
  unchanged. Saved settings are untouched (`native_settings` leaves unknown ids alone).

### Tests

Class-of-bug tests (the bug class: a speaker kind or route that the inventory can produce but
announce silently mishandles):

1. For every `Speaker.KINDS` value, online/offline/disabled: `plan()` gives a job whose route
   is in the deliver route table or a final status; `deliver()` returns a status for every job;
   `announce(..., detail=True)` returns exactly one valid status per requested id. A new kind
   added without a route fails this test.
2. A static check that every `kind` `inventory` writes is in `Speaker.KINDS` and `TITLES`.

Display tests (`hub_settings/test_speakers.py`, `hub/tests/test_alerts.py`):
- inventory: enrolled screen -> row; removed -> row gone; name change follows; offline without
  a live socket.
- announce: played on ack; `failed` on timeout, `error`, `busy`; an ack from another socket is
  ignored; `offline` sends nothing; night -> `quiet` (both with and without
  `respect_quiet_hours`); disabled or volume 0 -> `unsupported`; mixed Sonos + screen in one
  call; the clip path is signed and served by `ClipMiddleware` to a cookie-less request.
- broker: `speakers.list/devices/announce` show and accept `display:` ids.
- JS (node harness next to `alerts_harness.js`): a `speak` plays and answers once; the same
  text from an alert and an announce plays once in either order; talk-back held or a
  conversation -> `busy`; a bad path is refused; iframes ignore it.
- Selenium: a display-sized signed-in kiosk page bound to a `WallScreen` gets a real announce
  and the hub sees `playing` (headless Chrome with `--autoplay-policy=no-user-gesture-required`).
- `hub_smoke` unchanged.

## 8. Repos and PR sequence

| # | Repo | PR | Ships by |
|---|---|---|---|
| 1 | BlackDiamondHub | `feat/screen-speakers`: display kind + migration, inventory source, plan/deliver route, `speak`/`spoke` on the alerts socket, `alerts.js`/`chimes.js` playback + dedupe + busy, Settings -> Speech lists screens (existing table and switch), tests above. Needs ux review of the label and the Speech table. | Watchtower, MI and SP together (hub image); check MI first by ear, then SP |
| 2 | bdh-sdk | `docs/display-speakers`: docstrings only (`devices()` kinds). | next SDK release; no pin bump needed |
| 3 | SmartHQ (optional) | Help text "If none is picked, nothing is spoken" stays true; optionally mention wall screens. ux call. | app beta |

No bdh-display change. No supervisor change. No catalog change.

Verification after deploy (MI, then SP): Settings -> Speech lists "<name> (Wall screen)",
online; the Speech test button plays on the screen; an Announcements button aimed at the
screen plays once; a Timers timer aimed at the screen speaks once (dedupe); the hub log shows
`display:<id>=display:played`. The `offline` case is proven by tests on builder.mi, not by
taking a real screen down. Put the MI screen watchdog in dry-run before any check that reloads
the screen.

## 9. Alternatives rejected

1. **Reuse the alert channel** (push an `Alert(speak=...)` to the chosen screen). Alerts are a
   group broadcast with pop-up UI and audience rules, have no acknowledgement, and the night
   rule lives only in the page. A targeted `speak` message is smaller and gives a real result.
2. **Native playback in the APK** (a `BDHDisplay.playClip(url)` bridge, or the hub calling the
   kiosk's `:8787`). Needs an APK release and Connect upload at both sites, and `:8787` is an
   unauthenticated debug server. The WebView already plays audio. Revisit only if WebView
   playback proves unreliable.
3. **The page fetches `/hub/api/tts/?text=`** as alerts do. It re-derives the clip from text,
   puts the message in the URL and depends on the page session; the signed clip already exists.
4. **Identity by IP, per-tab screen id or Connect device id.** See §3.
5. **An "All screens" speaker now.** One screen per site; see §3.
6. **Do the whole driver-class refactor first.** The capability model already exists; a class
   per driver would be churn with no user-visible gain.
7. **Let the caller's `respect_quiet_hours` decide for screens.** Screens are already silent
   overnight for every pop-up; an announcement waking the lodge through the screen at 02:00
   while its own chimes are silent would be inconsistent.

## 10. Risks and open questions

Risks:
- R1. A frozen page (JS alive enough to hold the socket but not play) reports `failed` after
  6 s, which holds that call 6 s; acceptable.
- R2. Screens and alerts share one socket; a burst of announcements can't starve alerts
  (the `Gate` and the broker rate limit already cap announce at about one at a time).
- R3. Rollback: an older hub image sees `kind="display"` rows. Its `plan()` treats an unknown
  kind as an HA media player and, with `online` true and no HA entity, would try HA and fail
  (`failed`), and its `list_speakers` would still list the screen. Harmless (`failed`), but the
  PR description must say so; no cleanup step is needed.
- R4. The registry is per process: anything that announces from another process (a management
  command) sees every screen `offline`. Nothing does today.
- R5. Pop-up chime volume now also sets announcement loudness on the screen; an admin who
  turned pop-ups down to hear less also hears announcements less. Accepted (one knob per screen).

Open questions for Stefan:
- Q1. Screens silent during the display's "Dark overnight" window even when the app didn't ask
  for quiet hours (proposed), or follow the app like Sonos?
- Q2. While a voice conversation or doorbell talk-back is on: skip the screen and report
  `failed` (proposed, simplest), or wait up to ~30 s and then play?
- Q3. Show a small caption on the screen while it speaks (ux), or audio only (proposed)?
- Q4. Label "<name> (Wall screen)" reads badly if a screen's name already says "screen". Ask
  admins to name screens by room (e.g. "Great room"), or drop the suffix when the name already
  contains it? (ux)
