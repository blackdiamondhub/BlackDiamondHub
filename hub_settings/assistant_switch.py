"""The voice assistant's on/off switch.

Off, the voice app stops listening for its wake word and the kiosk closes
the mic stream it opened for it: ``display.views.kiosk_api`` leaves the
voice app out and the home page tells the kiosk at once. Only the
assistant: other apps' mic use (camera talk-back) is untouched.

The switch is flipped by a tap on the home page (any mode), an admin in
Settings, or an app with the ``assistant.control`` permission (the stays
app turning it back on before a stay, the voice app's "turn yourself
off"). It stays as last set: nothing turns it back on by itself. Every
change is kept in :class:`~hub_settings.models.AssistantSwitch`.
"""
import logging

from django.db import transaction

from .models import AssistantSwitch

log = logging.getLogger(__name__)

HISTORY = 200
MAX_REASON = 120
SOURCES = ("screen", "admin", "mcp")


def _row():
    return AssistantSwitch.objects.order_by("-at", "-id").first()


def state():
    """``{"enabled", "changed_at", "source", "actor", "reason"}``; on until first set."""
    row = _row()
    if row is None:
        return {"enabled": True, "changed_at": None, "source": "", "actor": "", "reason": ""}
    return {"enabled": row.enabled, "changed_at": row.at.isoformat(), "source": row.source,
            "actor": row.actor, "reason": row.reason}


def enabled():
    row = _row()
    return True if row is None else row.enabled


def set_enabled(on, source, actor="", reason=""):
    """Turn the assistant on or off; returns the new :func:`state`.

    Setting it to what it already is changes nothing (and isn't recorded).
    """
    if not isinstance(on, bool):
        raise TypeError("on must be a bool")
    if source not in SOURCES and not source.startswith("app:"):
        raise ValueError(f"unknown source {source!r}")
    with transaction.atomic():
        current = AssistantSwitch.objects.select_for_update().order_by("-at", "-id").first()
        if (True if current is None else current.enabled) != on:
            AssistantSwitch.objects.create(enabled=on, source=source[:40], actor=(actor or "")[:150],
                                           reason=(reason or "").strip()[:MAX_REASON])
            log.info("voice assistant turned %s by %s %s", "on" if on else "off", source, actor)
            stale = AssistantSwitch.objects.order_by("-at", "-id").values_list("id", flat=True)[HISTORY:]
            AssistantSwitch.objects.filter(id__in=list(stale)).delete()
    return state()


def history(limit=50):
    return list(AssistantSwitch.objects.order_by("-at", "-id")[:limit])


VOICE_APP = "voice"
WAKE_SETTING = "wake_word"


def _voice_spec():
    from hub.modes import plugins

    return next((s for s in plugins() if s.id == VOICE_APP), None)


def wake_phrase():
    """The wake word the voice app is set to, as its settings label it
    ("Hey Juniper"), read the way the app reads it (the saved value, else the
    environment or the setting's default). "" when the hub can't tell: no
    voice app, no such setting, or a value its choices don't name."""
    from bdh_sdk.settings import app_setting

    spec = _voice_spec()
    setting = next((s for s in (getattr(spec, "settings", None) or ()) if s.key == WAKE_SETTING), None)
    if setting is None:
        return ""
    try:
        labels = {str(c[0]): str(c[1]) for c in setting.choices or () if isinstance(c, (list, tuple)) and len(c) == 2}
        value = app_setting(VOICE_APP, WAKE_SETTING, setting.default)
    except Exception:  # noqa: BLE001 - leave the line out rather than guess
        log.debug("wake word unreadable", exc_info=True)
        return ""
    return labels.get(str(value), "")


def installed():
    """Whether there's a voice assistant to switch (the ``voice`` app)."""
    from hub.modes import plugins

    return any(spec.id == VOICE_APP for spec in plugins())


def for_page():
    """What the home page's switch shows: ``{"enabled": bool}``, or None without a voice app."""
    return {"enabled": enabled()} if installed() else None
