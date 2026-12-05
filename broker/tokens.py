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
