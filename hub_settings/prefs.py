"""Preferences: the household's standing preferences (Settings → Preferences).

"No olives", "nut allergy (Stefan)", "quiet after 10 pm": short statements
the household keeps on the hub, for the voice assistant and the apps it uses.

This module and the staff Settings views (``prefs_views``) are the only code
that touches :class:`~hub_settings.models.Preference` (a test enforces it).
Everything else goes through one gate, :func:`released_to`: preferences are
released only to a voice session bound to a screen with an admin signed in
on it right now (ADMIN mode), and only while the site has them switched on
(``prefs_enabled``, default off). Guest sessions (stay or no stay), MCP and the
sessionless tool listing never get them; nor do the home screen, tiles,
shortcuts, actions, status or any cache.

Released, they reach:

* the model, through the hub tools ``hub__preferences``,
  ``hub__remember_preference`` and ``hub__forget_preference`` (``hub.tools``);
* an app's ``run_tool`` hook as ``prefs`` (:func:`for_app`), when the app
  holds ``prefs.read`` and is one of the assistant's apps.

A session that got any is remembered (:func:`mark_released`): if it later
calls in another mode (the admin signed out mid-conversation) the hub ends
it, and its audit events are redacted (``hub.tools``).

Entries are household-wide (``scope`` = ``household``; guest or stay scopes
later). Text is one line of at most 120 characters, no control characters
and no links, and is handed to the model as JSON statements by the
household, never as instructions.
"""
import re
import threading
import time
import unicodedata

from bdh_sdk import prefs as sdk
from bdh_sdk.settings import app_setting
from bdh_sdk.tools import SESSION_SECONDS, VOICE
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import AppSetting, Preference

ENABLED = "prefs_enabled"
GRANT = "prefs.read"
HOUSEHOLD = Preference.HOUSEHOLD
KINDS = sdk.KINDS
KIND_LABELS = dict(Preference.KINDS)
MAX_TEXT = sdk.MAX_TEXT
MAX_ENTRIES = sdk.MAX_ENTRIES
NOTE = sdk.NOTE
MAX_SOURCE = 200

READ_TOOL = "hub__preferences"
REMEMBER_TOOL = "hub__remember_preference"
FORGET_TOOL = "hub__forget_preference"
TOOLS = (READ_TOOL, REMEMBER_TOOL, FORGET_TOOL)
WITHHELD = "(withheld: preferences)"

_URL = re.compile(
    r"[a-z][a-z0-9+.-]*://|\bwww\.|\b(?:https?|ftp|mailto|data|javascript|file|tel|sms):"
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|ca|co|uk|us|app|dev|ly|me|info|biz|xyz|ai|gg|to|sh)\b",
    re.IGNORECASE)

# Sessions preferences were released to, by sid: kept as long as their token lasts.
_lock = threading.Lock()
_released = {}


class Invalid(ValueError):
    """Text, kind or limits refused; the message is safe to show."""


# --- the switch ----------------------------------------------------------------

def enabled():
    return app_setting("hub", ENABLED, False) is True


def set_enabled(on, user=None):
    AppSetting.objects.update_or_create(app_id="hub", key=ENABLED,
                                        defaults={"value": bool(on), "updated_by": user})


# --- entries -------------------------------------------------------------------

def clean_text(text):
    """``text`` tidied (outer spaces and runs of spaces), or :class:`Invalid`."""
    if not isinstance(text, str):
        raise Invalid("Say what the preference is.")
    text = unicodedata.normalize("NFC", text)
    for ch in text:
        if ch in "\r\n" or unicodedata.category(ch) in ("Zl", "Zp"):
            raise Invalid("Keep it to one line.")
        if unicodedata.category(ch).startswith("C") and ch != "\t":
            raise Invalid("That has characters that aren't allowed.")
    text = " ".join(text.split())
    if not text:
        raise Invalid("Say what the preference is.")
    if len(text) > MAX_TEXT:
        raise Invalid(f"Keep it to {MAX_TEXT} characters or fewer.")
    if _URL.search(text):
        raise Invalid("Links and web addresses aren't allowed.")
    return text


def clean_kind(kind):
    if kind not in KINDS:
        raise Invalid("Pick diet & allergies, likes & dislikes or general.")
    return kind


def _household():
    return Preference.objects.filter(scope=HOUSEHOLD)


def entries():
    """Every household entry, for the Settings page (never for a session):
    diet first, then likes, then general, oldest first within each."""
    return sorted(_household(), key=lambda p: (KINDS.index(p.kind) if p.kind in KINDS else len(KINDS), p.created_at, p.pk))


def count():
    return _household().count()


def add(text, kind, source):
    """Save a new entry; returns it. Refused while switched off (deleting isn't)."""
    text, kind = clean_text(text), clean_kind(kind)
    if not enabled():
        raise Invalid("Preferences are switched off; turn them on to add or change entries.")
    with transaction.atomic():
        if _household().count() >= MAX_ENTRIES:
            raise Invalid(f"There are already {MAX_ENTRIES} preferences; remove one first.")
        now = timezone.now()
        return Preference.objects.create(text=text, kind=kind, scope=HOUSEHOLD,
                                         source=str(source or "")[:MAX_SOURCE], created_at=now, updated_at=now)


def edit(pref_id, text, kind):
    text, kind = clean_text(text), clean_kind(kind)
    if not enabled():
        raise Invalid("Preferences are switched off; turn them on to add or change entries.")
    updated = _household().filter(pk=pref_id).update(text=text, kind=kind, updated_at=timezone.now())
    if not updated:
        raise Invalid("That preference isn't there any more.")


def forget(pref_id):
    """Delete one entry; returns its text, or None if there was none."""
    pref = _household().filter(pk=pref_id).first()
    if pref is None:
        return None
    pref.delete()
    return pref.text


def delete_all():
    deleted, _ = _household().delete()
    return deleted


def describe_source(source):
    """Who added an entry, for the Settings page."""
    kind, _, who = (source or "").partition(":")
    if kind == "settings" and who:
        return f"{who}, in Settings"
    if kind == "voice" and who:
        user, _, screen = who.partition("@")
        return f"{user}, by voice" + (f" ({screen[:8]})" if screen else "")
    return source or "Unknown"


# --- the gate ------------------------------------------------------------------

def released_to(session, mode=None):
    """Whether ``session`` may have preferences right now: switched on, a
    voice session bound to a screen, and ADMIN mode (re-resolved unless the
    caller just resolved ``mode``). The one gate everything goes through."""
    from hub.plugins import ADMIN
    from hub.tools import session_mode

    if not enabled() or not isinstance(session, dict):
        return False
    if session.get("kind") != VOICE or not isinstance(session.get("bind"), dict) \
            or not session["bind"].get("screen") or not session.get("sid"):
        return False
    return (mode if mode is not None else session_mode(session)) == ADMIN


def mark_released(sid):
    now = time.monotonic()
    with _lock:
        _released[sid] = now
        for k, v in list(_released.items()):
            if now - v > SESSION_SECONDS * 2:
                del _released[k]


def was_released(sid):
    with _lock:
        return sid in _released


def reset():
    """Forget which sessions got preferences (tests)."""
    with _lock:
        _released.clear()


def _payload(with_ids=False):
    items = []
    for p in _household().order_by("created_at", "id")[:MAX_ENTRIES]:
        item = {"text": p.text, "kind": p.kind}
        if with_ids:
            item = {"id": p.pk, **item}
        items.append(item)
    # Diet and allergy entries first: they are always included and matter most.
    items.sort(key=lambda i: i["kind"] != sdk.DIET)
    return items


def for_model(session, mode=None):
    """The ``hub__preferences`` answer: the entries (with ids, to forget one),
    framed as statements by the household. Raises :class:`Invalid` if not released."""
    if not released_to(session, mode):
        raise Invalid("Preferences aren't available in this conversation.")
    mark_released(session["sid"])
    return {"household_preferences": _payload(with_ids=True), "preferences_note": NOTE}


def _holds_grant(app_id):
    if "broker" not in settings.INSTALLED_APPS:
        return False
    from broker.models import AppInstall

    install = AppInstall.objects.filter(app_id=app_id, enabled=True).first()
    return install is not None and GRANT in install.grants


def for_app(session, mode, app_id):
    """What to pass ``app_id``'s ``run_tool`` as ``prefs``: the entries'
    ``{text, kind}`` (no ids, no sources), or None when it gets nothing."""
    from hub.tools import chosen_apps

    if not released_to(session, mode) or app_id not in chosen_apps() or not _holds_grant(app_id):
        return None
    items = _payload()
    if not items:
        return None
    mark_released(session["sid"])
    return items


def apps_with_grant():
    """The installed apps holding ``prefs.read``: ``[(app_id, name, used by the assistant)]``."""
    if "broker" not in settings.INSTALLED_APPS:
        return []
    from broker import names
    from broker.models import AppInstall
    from hub import quick
    from hub.modes import plugins
    from hub.tools import chosen_apps

    chosen = chosen_apps()
    specs = {s.id: s for s in plugins()}
    out = []
    for install in AppInstall.objects.order_by("app_id"):
        if GRANT in install.grants:
            spec = specs.get(install.app_id)
            out.append({"id": install.app_id, "name": quick.app_label(spec) if spec else names.install_name(install),
                        "enabled": install.enabled, "assistant": install.app_id in chosen})
    return out


# --- voice ---------------------------------------------------------------------

def voice_source(session):
    """``voice:<admin>@<screen>`` for an entry saved from ``session``."""
    from hub import assist, screens

    user = screens.staff_user(assist.bound_screen(session.get("bind")))
    who = user.get_username() if user is not None else "admin"
    return f"voice:{who}@{(session.get('bind') or {}).get('screen', '')}"


def remember(session, mode, text, kind):
    if not released_to(session, mode):
        raise Invalid("Preferences aren't available in this conversation.")
    pref = add(text, kind, voice_source(session))
    mark_released(session["sid"])
    return {"saved": {"id": pref.pk, "text": pref.text, "kind": pref.kind},
            "note": "Saved for the household. Tell the user what was saved."}


def forget_by_voice(session, mode, pref_id):
    if not released_to(session, mode):
        raise Invalid("Preferences aren't available in this conversation.")
    mark_released(session["sid"])
    text = forget(pref_id)
    if text is None:
        raise Invalid("There's no preference with that id; list them first.")
    return {"forgotten": {"id": pref_id, "text": text}}
