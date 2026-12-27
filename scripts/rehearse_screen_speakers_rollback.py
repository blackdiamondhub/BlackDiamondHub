"""#597 rollback rehearsal phases (``scripts/rehearse_screen_speakers_rollback.sh`` runs each in ``manage.py shell``).

The screen-speakers tree (``new*`` phases) and the older hub (``old``) run against ONE populated Postgres
database. State between phases is the database plus /share. Nothing here reaches Sonos, Home Assistant or a
speech engine: the inventory refresh is a no-op and, where a Sonos room must "play", the sender is a stub.

Screens are set up, checked in and removed through the hub's own endpoints (Settings -> Wall screens -> Set up,
the kiosk app's device/enrol and device/check-in, Settings -> Remove), on whichever hub runs the phase.

Phase name: env REH_PHASE. REH_INJECT=phase makes the ``new`` phase fail one check on purpose (to prove a failed
phase fails the run).
"""
import hashlib
import json
import os
import secrets
import sys
from unittest import mock

SHARE = os.environ.get("REH_SHARE", "/share")
PHASE = os.environ["REH_PHASE"]
FAILS = []


def say(*a):
    print(f"[{PHASE}]", *a, flush=True)


def check(what, ok, got=None):
    say(("PASS " if ok else "FAIL ") + what + ("" if ok or got is None else f" (got {got!r})"))
    if not ok:
        FAILS.append(what)


def save(obj):
    with open(f"{SHARE}/rig.json", "w") as f:
        json.dump(obj, f)


def load():
    with open(f"{SHARE}/rig.json") as f:
        return json.load(f)


def settings_digest():
    from hub_settings.models import AppSetting

    rows = AppSetting.objects.filter(app_id__in=["announcements", "smarthq"]).order_by("app_id", "key")
    text = json.dumps([[r.app_id, r.key, r.value] for r in rows], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest(), text


def quiet_network():
    """No Sonos/HA discovery, and a Sonos room that "plays" whatever it is sent."""
    from hub_settings import speakers as hub
    from hub_settings.speakers import inventory

    mock.patch.object(inventory, "refresh", lambda *a, **k: None).start()
    mock.patch("bdh_sdk.speakers.ha_tts_audio", return_value=(b"ID3fake", "audio/mpeg")).start()
    mock.patch.object(hub, "announce_clips", return_value=[]).start()
    mock.patch.object(hub, "_send", side_effect=lambda jobs, *a, **k: {j.id: "played" for j in jobs}).start()


def admin():
    from django.test import Client

    c = Client()
    assert c.login(username="reh", password="reh-pw")
    return c


def enrol(name):
    """Set a screen up the way the kiosk does: an admin's page on it asks Settings for a code, the app posts
    device/enrol with that code, its secret and the page's session, then checks in with its credential."""
    from django.urls import reverse

    c = admin()
    r = c.post(reverse("hub_settings_wallscreens_enrol"), {"name": name})
    code = r.json().get("code") if r.status_code == 200 else None
    check(f"Settings -> Wall screens -> Set up gives a code for {name}", bool(code), (r.status_code, r.content[:80]))
    secret = secrets.token_urlsafe(32)
    r = c.post(reverse("wallscreens_enrol"), json.dumps({"code": code, "secret": secret, "version": "1.24"}),
               content_type="application/json")
    public_id = r.json().get("id") if r.status_code == 200 else None
    check(f"device/enrol sets {name} up", bool(public_id), (r.status_code, r.content[:80]))
    r = c.post(reverse("wallscreens_check_in"), '{"version": "1.24"}', content_type="application/json",
               HTTP_AUTHORIZATION=f"BDH-Screen {public_id}:{secret}")
    check(f"device/check-in accepts {name}'s credential", r.status_code == 200 and r.json().get("ok") is True,
          r.status_code)
    return public_id


def remove(public_id):
    from django.urls import reverse

    r = admin().post(reverse("hub_settings_wallscreens_remove", args=[public_id]))
    return r.status_code == 200 and r.json().get("ok") is True


def populate():
    from django.contrib.auth import get_user_model
    from hub_settings.models import AppSetting, ScreenSpeakerSetting, Speaker
    from wallscreens.models import WallScreen

    get_user_model().objects.create_user("reh", password="reh-pw", is_staff=True)
    great = WallScreen.objects.get(public_id=enrol("Great room"))
    lobby = WallScreen.objects.get(public_id=enrol("Lobby Screen"))
    check("the screens checked in as BDH Display 1.24", [great.app_version, lobby.app_version] == ["1.24", "1.24"],
          [great.app_version, lobby.app_version])
    ScreenSpeakerSetting.objects.create(public_id=lobby.public_id, enabled=False)
    Speaker.objects.create(native_id="sonos:RINCON_REH1", kind=Speaker.SONOS, driver="sonos", name="Kitchen",
                           caps={"audio": True, "duck": True, "text": False, "volume": True, "audio_clip": True},
                           address="10.0.0.5", online=True)
    Speaker.objects.create(native_id="alexa:ha:media_player.echo", kind=Speaker.ALEXA, driver="alexa",
                           name="Echo", caps={"audio": False, "duck": False, "text": True, "volume": False},
                           ha_instance="ha", ha_entity="media_player.echo")
    Speaker.objects.create(native_id="ha:ha:media_player.den", kind=Speaker.HA, driver="ha", name="Den",
                           caps={"audio": True, "duck": True, "text": False, "volume": False},
                           ha_instance="ha", ha_entity="media_player.den")
    g, lo = "display:" + great.public_id, "display:" + lobby.public_id
    AppSetting.objects.create(app_id="announcements", key="speakers", value=["sonos:RINCON_REH1", g])
    AppSetting.objects.create(app_id="smarthq", key="speakers", value=[g, lo])
    save({"great": great.public_id, "lobby": lobby.public_id, "digest": settings_digest()[0]})
    say("populated: 2 wall screens (Lobby Screen switched off), Sonos/Alexa/HA rows, 2 app settings with screens")


def pairs():
    from hub_settings.speakers import inventory

    return dict(inventory.pairs())


def new_checks(again=False):
    from django.test import Client
    from hub_settings.models import ScreenSpeakerSetting
    from hub_settings.speakers import HubSpeakers, inventory

    rig = load()
    g, lo = "display:" + rig["great"], "display:" + rig["lobby"]
    quiet_network()
    listed = pairs()
    check("the picker lists the switched-on screen as 'Great room (Wall screen) - offline'",
          listed.get(g) == "Great room (Wall screen) - offline", listed.get(g))
    check("the switched-off screen isn't listed", lo not in listed, sorted(listed))
    check("the switch is kept", ScreenSpeakerSetting.objects.get(public_id=rig["lobby"]).enabled is False)
    got = HubSpeakers().announce("Rehearsal", [g], detail=True)
    check("announce on a screen with no page -> offline", got == {g: "offline"}, got)
    got = HubSpeakers().announce("Rehearsal", ["sonos:RINCON_REH1", g], detail=True)
    check("mixed Sonos + screen -> played/offline", got == {"sonos:RINCON_REH1": "played", g: "offline"}, got)
    c = Client()
    assert c.login(username="reh", password="reh-pw")
    from django.urls import reverse
    r = c.post(reverse("hub_settings_speech_test"), {"text": "Rehearsal", "speaker": g})
    check("Settings -> Speech Test on the screen says it is offline",
          "Great room (Wall screen) is offline" in r.json().get("message", ""), r.json())
    digest, text = settings_digest()
    check("app speaker settings are byte-identical to the populated ones", digest == rig["digest"], text)
    inventory.native_settings()
    check("native_settings() leaves the screen ids alone", settings_digest()[0] == rig["digest"],
          settings_digest()[1])
    if os.environ.get("REH_INJECT") == "phase" and not again:
        check("an injected failure (REH_INJECT=phase)", False, "injected")


def old_checks():
    from django.test import Client
    from django.urls import reverse
    from bdh_sdk import speakers as sdk
    from hub_settings.speakers import HubSpeakers, inventory
    from wallscreens.models import WallScreen

    rig = load()
    g = "display:" + rig["great"]
    quiet_network()
    listed = pairs()
    check("the old picker has no screens", not any(i.startswith("display:") for i in listed), sorted(listed))
    check("the old picker still lists Sonos", "sonos:RINCON_REH1" in listed, sorted(listed))
    got = HubSpeakers().announce("Rehearsal", [g], detail=True)
    check("old announce([screen], detail=True) -> {id: failed}", got == {g: "failed"}, got)
    try:
        HubSpeakers().announce("Rehearsal", [g])
        check("old screen-only default call raises AnnounceError", False, "no error")
    except sdk.AnnounceError as exc:
        check("old screen-only default call raises AnnounceError('announcement failed on every speaker')",
              str(exc) == "announcement failed on every speaker", str(exc))
    got = HubSpeakers().announce("Rehearsal", ["sonos:RINCON_REH1", g])
    check("old announce([sonos, screen]) -> [screen]", got == [g], got)
    c = Client()
    assert c.login(username="reh", password="reh-pw")
    r = c.get(reverse("hub_settings_speech"))
    check("old Settings -> Speech renders", r.status_code == 200, r.status_code)
    inventory.native_settings()
    digest, text = settings_digest()
    check("app speaker settings are byte-identical on the old hub", digest == rig["digest"], text)
    public_id = enrol("Rollback enrol")
    check("the old hub enrols a screen through its endpoints", WallScreen.objects.filter(public_id=public_id).exists())
    check("the old hub's Settings -> Remove answers ok", remove(public_id))
    check("the old hub removes it", not WallScreen.objects.filter(public_id=public_id).exists())
    check("the old hub's picker still has no screens", not any(i.startswith("display:") for i in pairs()))
    digest, text = settings_digest()
    check("app speaker settings are still byte-identical after enrol/remove on the old hub", digest == rig["digest"],
          text)


PHASES = {"populate": populate, "new": new_checks, "old": old_checks, "new_again": lambda: new_checks(True)}
PHASES[PHASE]()
mock.patch.stopall()
say("RESULT", "FAIL: " + "; ".join(FAILS) if FAILS else "all passed")
if FAILS:
    sys.exit(1)
