"""Settings → Speech: the voice the hub speaks announcements and alerts in.

The Azure key is write-only, like Home Assistant tokens: the page only says
whether one is saved. See :mod:`hub_settings.speech` for the engines, the
fallbacks and the clip cache, and :mod:`hub_settings.speakers` for the
speakers listed here.
"""
import re

from django.http import HttpResponse, JsonResponse
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from hub import navpath

from . import speakers as hub_speakers
from . import speech, vault
from .models import AppSetting, Speaker, SpeechClip
from .speakers import inventory
from .views import _render, saved_redirect, staff_page

SAMPLE = "Hello from the Black Diamond Hub. Dinner is ready."
VOICE_SAMPLE = "Hi, this is how announcements will sound."
TEST_SPEAKER_LIMIT = 200
LAN_BASE_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(:\d{1,5})?$")


def _save(key, value, user):
    if value is None:
        AppSetting.objects.filter(app_id="hub", key=key).delete()
    else:
        AppSetting.objects.update_or_create(app_id="hub", key=key, defaults={"value": value, "updated_by": user})


def _speakers():
    from bdh_sdk import speakers

    try:
        return speakers.list_speakers()
    except Exception:  # HA not set up or unreachable: no speakers to test on
        return []


# What each kind of speaker does with an announcement, in the Speakers table.
CAN = {Speaker.SONOS: "Plays audio, lowers music", Speaker.ALEXA: "Speaks the message", Speaker.HA: "Plays audio",
       inventory.DISPLAY: "Plays audio"}
APPS_SENTENCE = "Apps that already speak through pop-ups on the screen, such as {}, don't list wall screens."


def _status(row):
    if row.online:
        return "online"
    return "update" if getattr(row, "needs_update", False) else "offline"


def _speaker_rows():
    rows = list(Speaker.objects.order_by("name", "native_id")) + inventory.screen_rows()
    rows.sort(key=lambda r: (inventory.screens_first(r), r.name.lower(), r.native_id))
    return [{"row": r, "can": CAN.get(r.kind, "-"), "label": inventory.label(r), "status": _status(r)}
            for r in rows]


def _join(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def apps_sentence():
    """The Speakers card's sentence naming the apps not offered wall screens (``inventory.screens_allowed``),
    or "" when no installed app is left out."""
    names = inventory.apps_without_screens()
    return APPS_SENTENCE.format(_join(names)) if names else ""


def _page(request, errors=None, posted=None, status=200, message=""):
    cfg = speech.config()
    posted = posted or {}
    key_set = speech.key_saved()
    voices = speech.voices(cfg["region"]) if key_set else []
    voice = posted.get("voice") or cfg["voice"] or speech.DEFAULT_VOICE
    if voice not in {v for v, _label in voices}:
        voices = [(voice, voice)] + list(voices)
    return _render(
        request, "hub_settings/speech.html", "speech",
        engines=list(speech.ENGINES.items()), engine=posted.get("engine", cfg["engine"]),
        region=posted.get("region", cfg["region"]), voice=voice, voices=voices, voice_saved=bool(cfg["voice"]),
        key_set=key_set, vault_ok=vault.available(), speakers=_speakers(), sample=SAMPLE,
        speaker_rows=_speaker_rows(), apps_sentence=apps_sentence(),
        max_volume=posted.get("max_volume", hub_speakers.max_volume()),
        lan_base=posted.get("lan_base", hub_speakers.lan_base_override()),
        refreshed=request.GET.get("refreshed") == "1",
        clip_count=SpeechClip.objects.count(), errors=errors or {}, has_errors=bool(errors) or bool(message),
        message=message, just_saved=request.GET.get("saved") == "1", status=status,
    )


@staff_page
@sensitive_post_parameters()
@sensitive_variables("key")
def speech_settings(request):
    if request.method != "POST":
        return _page(request)
    post = request.POST
    if post.get("clear_key"):
        vault.delete_secret(speech.VAULT_OWNER, speech.AZURE_KEY)
        speech.clear_voices()
        return saved_redirect(request, f"{request.path}?saved=1")
    if post.get("refresh_speakers"):
        inventory._safe_refresh(force=True)
        return saved_redirect(request, f"{request.path}?refreshed=1")

    errors = {}
    engine = post.get("engine", "")
    if engine not in speech.ENGINES:
        errors["engine"] = "Pick an engine."
    region = post.get("region", "").strip().lower() or speech.DEFAULT_REGION
    if not speech.REGION_RE.match(region):
        errors["region"] = "An Azure region name, like westus3."
    voice = post.get("voice", "").strip()
    if voice and not speech.VOICE_RE.match(voice):
        errors["voice"] = "An Azure voice name, like en-US-AvaNeural."
    key = post.get("key", "").strip()
    if key:
        from bdh_sdk.secrets import check_value

        if not vault.available():
            errors["key"] = "The secret store has no key on this hub; see the README."
        else:
            try:
                check_value(key)
            except ValueError as exc:
                errors["key"] = str(exc)
    if engine == speech.AZURE and not key and not speech.key_saved():
        errors.setdefault("key", "Azure Speech needs a key.")
    max_volume = post.get("max_volume", "").strip()
    if max_volume and not (max_volume.isdigit() and 0 <= int(max_volume) <= 100):
        errors["max_volume"] = "A number from 0 to 100."
    lan_base = post.get("lan_base", "").strip().rstrip("/")
    if lan_base and not LAN_BASE_RE.match(lan_base):
        errors["lan_base"] = "Like http://192.168.1.10:8000, with no path."
    posted = {"engine": engine, "region": region, "voice": voice, "max_volume": max_volume, "lan_base": lan_base}
    if errors:
        return _page(request, errors, posted, status=400)

    _save(speech.ENGINE_KEY, engine, request.user)
    _save(speech.REGION_KEY, None if region == speech.DEFAULT_REGION else region, request.user)
    _save(speech.VOICE_KEY, voice or None, request.user)
    _save(hub_speakers.MAX_VOLUME_KEY,
          None if not max_volume or int(max_volume) == hub_speakers.DEFAULT_MAX_VOLUME else int(max_volume),
          request.user)
    _save(hub_speakers.LAN_BASE_KEY, lan_base or None, request.user)
    if key:
        vault.set_secret(speech.VAULT_OWNER, speech.AZURE_KEY, key, user=request.user)
    speech.clear_voices()
    return saved_redirect(request, f"{request.path}?saved=1")


def _text(request):
    text = speech.normalize(request.POST.get("text", "")) or SAMPLE
    if len(text) > speech.max_text():
        raise ValueError(f"At most {speech.max_text()} characters.")
    return text


@staff_page
@require_POST
def speech_preview(request):
    """The saved settings speaking ``text``, for the page's Play button."""
    from bdh_sdk import ha, speakers

    try:
        text = _text(request)
        out = speech.speak(text)
        if out is None:
            audio, content_type = speakers.tts_audio(text)
            engine = "ha"
        else:
            audio, content_type, engine = out
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    except (speech.SpeechError, ha.HAError):
        return JsonResponse({"ok": False, "message": "No speech engine worked; see the hub log."}, status=502)
    response = HttpResponse(audio, content_type=content_type)
    response["X-Speech-Engine"] = engine
    response["Cache-Control"] = "no-store"
    return response


@staff_page
@require_POST
def speech_voice_preview(request):
    """A short fixed sample in the engine, region and voice picked on the page, saved or not (the ▶
    beside Voice). An Azure voice must be one Azure lists for the region; without a saved key, or for
    another engine, it's that engine's own voice."""
    from bdh_sdk import speakers

    cfg = speech.config()
    engine = request.POST.get("engine", "")
    engine = engine if engine in speech.ENGINES else cfg["engine"]
    region = request.POST.get("region", "").strip().lower()
    region = region if speech.REGION_RE.match(region) else cfg["region"]
    voice = request.POST.get("voice", "").strip()
    if not speech.VOICE_RE.match(voice):
        return JsonResponse({"ok": False, "message": "Pick a voice from the list."}, status=400)
    try:
        if engine == speech.AZURE and speech.key_saved():
            listed = {name for name, _label in speech.voices(region)}
            if not listed:
                return JsonResponse({"ok": False, "message": "Couldn't get Azure's voices; check the region and key."},
                                    status=502)
            if voice not in listed:
                return JsonResponse({"ok": False, "message": "Pick a voice from the list."}, status=400)
            audio, content_type = speech.sample(VOICE_SAMPLE, speech.AZURE, voice, region)
        elif engine == speech.HA:
            audio, content_type = speakers.tts_audio(VOICE_SAMPLE)
        else:
            engine = speech.GOOGLE
            audio, content_type = speech.sample(VOICE_SAMPLE, speech.GOOGLE)
    except Exception as exc:  # noqa: BLE001 - Azure, Google (gTTS) or HA failing
        name = speech.ENGINES.get(engine, engine)
        return JsonResponse({"ok": False, "message": f"{name} couldn't say it ({type(exc).__name__})."}, status=502)
    response = HttpResponse(audio, content_type=content_type)
    response["X-Speech-Engine"] = engine
    response["Cache-Control"] = "no-store"
    return response


@staff_page
@require_POST
def speaker_enabled(request):
    """The "Offer for announcements" switch of one speaker (``id``, ``enabled`` 1/0); a wall screen's
    (``display:<public_id>``) is kept in ``ScreenSpeakerSetting``."""
    from wallscreens.models import WallScreen

    from .models import ScreenSpeakerSetting

    enabled = request.POST.get("enabled")
    if enabled not in ("0", "1"):
        return JsonResponse({"ok": False, "message": "Say on or off."}, status=400)
    ident = request.POST.get("id", "")
    if ident.startswith(inventory.DISPLAY_PREFIX):
        public_id = ident[len(inventory.DISPLAY_PREFIX):]
        updated = WallScreen.objects.filter(public_id=public_id).exists()
        if updated:
            ScreenSpeakerSetting.objects.update_or_create(public_id=public_id, defaults={"enabled": enabled == "1"})
    else:
        updated = Speaker.objects.filter(native_id=ident).update(enabled=enabled == "1")
    if not updated:
        return JsonResponse({"ok": False, "message": "No such speaker; refresh the page."}, status=404)
    return JsonResponse({"ok": True, "enabled": enabled == "1"})


# Settings → Speech Test: what each result says, and its colour (ok, neutral or error). {label} is the
# speaker's bare label (never with " - offline").
PLAYED_TEXT = ("Played on {label}.", "ok")
UNCONFIRMED = ("Sent, but {label} didn't confirm it played.", "error")
SCREEN_TEXTS = {
    "offline": ("{label} is offline. Check that the screen is on and showing the hub.", "error"),
    "old_kiosk": ("{label} can't play announcements until its BDH Display app is updated "
                  "(it has {version}; needs 1.24 or later).", "neutral"),
    "old_kiosk_unknown": ("{label} needs BDH Display 1.24 or later.", "neutral"),
    "quiet": (f"Not played: {{label}} stays quiet overnight ({navpath.settings('Display', 'Dark overnight')}).",
              "neutral"),
    "volume_0": (f"Not played: {{label}} has Pop-up sound volume at 0 ({navpath.settings('Display')}).", "neutral"),
    "switched_off": ("Not played: {label} is switched off for announcements.", "neutral"),
    "busy": ("Not played: {label} was busy with the doorbell or the voice assistant. Try again in a moment.",
             "neutral"),
}
OTHER_TEXTS = {
    "offline": ("{label} is offline.", "error"),
    "unsupported": ("Not played: {label} can't play this.", "neutral"),
    "switched_off": ("Not played: {label} is switched off for announcements.", "neutral"),
    "quiet": ("Not played: {label} is in quiet hours.", "neutral"),
    "failed": ("{label} didn't play it.", "error"),
}


def test_result(row, status, reason):
    """``(message, tone)`` for one speaker's Test result."""
    label = inventory.name_label(row) if row is not None else "That speaker"
    if status == "played":
        text, tone = PLAYED_TEXT
    elif row is not None and row.kind == inventory.DISPLAY:
        if status == "quiet":
            reason = "quiet"
        elif status == "offline" and reason not in ("old_kiosk", "old_kiosk_unknown"):
            reason = "offline"
        text, tone = SCREEN_TEXTS.get(reason, UNCONFIRMED)
    else:
        text, tone = OTHER_TEXTS.get(reason) or OTHER_TEXTS.get(status) or OTHER_TEXTS["failed"]
    return text.format(label=label, version=getattr(row, "version", "") or "an older version"), tone


@staff_page
@require_POST
def speech_test(request):
    """Speak ``text`` on one speaker with the saved settings, and say what happened there."""
    from bdh_sdk import speakers

    speaker = request.POST.get("speaker", "")[:TEST_SPEAKER_LIMIT]
    known = ({eid for eid, _label in _speakers()} | set(Speaker.objects.values_list("native_id", flat=True))
             | {r.native_id for r in inventory.screen_rows()})
    if speaker not in known:
        return JsonResponse({"ok": False, "tone": "error", "message": "Pick a speaker."}, status=400)
    reasons = {}
    try:
        text = _text(request)
        statuses = hub_speakers.HubSpeakers().announce(text, [speaker], detail=True, reasons=reasons)
    except ValueError as exc:
        return JsonResponse({"ok": False, "tone": "error", "message": str(exc)}, status=400)
    except speakers.AnnounceError as exc:
        return JsonResponse({"ok": False, "tone": "error", "message": f"Couldn't play it: {exc}"}, status=502)
    row = inventory._lookup([speaker]).get(speaker)
    status = statuses.get(speaker, "failed")
    message, tone = test_result(row, status, reasons.get(speaker, ""))
    return JsonResponse({"ok": status == "played", "tone": tone, "message": message})