"""App tokens: derived from SECRET_KEY, so the hub stores only a generation."""
import hmac

from bdh_sdk.identity import app_token
from django.conf import settings

from .models import AppInstall, is_reserved


def token_for(install):
    return app_token(settings.SECRET_KEY, install.app_id, install.generation)


def previous_token(install):
    """The token a pending change replaces (#505): still accepted until the
    change is confirmed, so the app isn't locked out meanwhile; "" otherwise."""
    if not install.settings_pending or not install.previous_generation:
        return ""
    return app_token(settings.SECRET_KEY, install.app_id, install.previous_generation)


def signing_tokens(install):
    """``[(token, generation), ...]`` to sign a hub→app call with, in order (#505).

    While a token change is pending the app may still run the previous token,
    so that is tried first and the new one once after an auth refusal
    (:func:`confirm_token`). Read from the row, not the cached install: a
    change made in another process is seen at once.
    """
    pk = getattr(install, "pk", None)
    row = (AppInstall.objects.filter(pk=pk)
           .values("generation", "settings_pending", "previous_generation").first()) if pk else None
    if row is None:
        row = {"generation": install.generation,
               "settings_pending": getattr(install, "settings_pending", False),
               "previous_generation": getattr(install, "previous_generation", None)}
    new = (app_token(settings.SECRET_KEY, install.app_id, row["generation"]), row["generation"])
    previous = row["previous_generation"]
    if row["settings_pending"] and previous:
        return [(app_token(settings.SECRET_KEY, install.app_id, previous), previous), new]
    return [new]


def confirm_token(install, generation):
    """The app accepted ``generation``'s token: the pending change is in place,
    and the token it replaced is retired. Only if that is still the pending one."""
    done = AppInstall.objects.filter(pk=install.pk, generation=generation, settings_pending=True).update(
        settings_pending=False, previous_generation=None)
    if done and install.generation == generation:
        install.settings_pending, install.previous_generation = False, None
    return bool(done)


def bearer(header):
    scheme, _, token = (header or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def authenticate(token):
    """The enabled install ``token`` belongs to, or None.

    The SDK's client sends only the token, so every enabled app is checked
    (there are a handful), each with a constant-time compare. While a token
    change is pending, the token it replaces is accepted too (#505).
    """
    if not token:
        return None
    found = None
    for install in AppInstall.objects.filter(enabled=True):
        if is_reserved(install.app_id):
            continue
        if hmac.compare_digest(token_for(install), token):
            found = install
        previous = previous_token(install)
        if previous and hmac.compare_digest(previous, token):
            found = install
    return found
