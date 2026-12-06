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
    """The app was seen using ``generation``'s token (it accepted a call signed
    with it, or signed one of its own): the pending change is in place, and
    the token it replaced is retired. Only if that is still the pending one.
    A supervisor's acknowledgement of the settings is not this: it may not
    have restarted the app yet."""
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
    found, current = None, False
    for install in AppInstall.objects.filter(enabled=True):
        if is_reserved(install.app_id):
            continue
        if hmac.compare_digest(token_for(install), token):
            found, current = install, True
        previous = previous_token(install)
        if previous and hmac.compare_digest(previous, token):
            found, current = install, False
    if found is not None:
        # Which container's token this is: Home Assistant access is bound to
        # it during an update (broker.ha_policy.grants_for_call).
        found.auth_generation = found.generation if current else found.previous_generation
    if found is not None and current and found.settings_pending:
        # The app signs with its new token: it runs it, so the change is
        # confirmed and the one it replaced retired (#505).
        confirm_token(found, found.generation)
    return found
