"""Signs the hub in as admin while an admin stay is in progress.

An app that reports stays marks some of them admin (``Stay.admin``), e.g.
when the household itself is staying. Nothing is stored in the session: each request
checks the current stay, so the hub signs itself out when the stay ends.
Anyone on the network gets admin access during the stay, like at the kiosk.
"""
import logging

from bdh_sdk.plugins import stay_is_admin
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils.functional import SimpleLazyObject

from .modes import current_stay

logger = logging.getLogger(__name__)


def admin_stay_user():
    return getattr(settings, "HUB_ADMIN_STAY_USER", "")


def _resolve(request, user, username):
    if user.is_authenticated:
        return user
    stay = current_stay(request)
    if not stay_is_admin(stay):
        return user
    model = get_user_model()
    try:
        admin = model.objects.get(**{model.USERNAME_FIELD: username, "is_active": True})
    except model.DoesNotExist:
        logger.warning("Admin stay user %r doesn't exist or is inactive", username)
        return user
    request.admin_stay = True
    return admin


class AdminStayMiddleware:
    """Goes after AuthenticationMiddleware; off unless HUB_ADMIN_STAY_USER is set."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        username = admin_stay_user()
        if username:
            user = request.user
            request.user = SimpleLazyObject(lambda: _resolve(request, user, username))
        return self.get_response(request)