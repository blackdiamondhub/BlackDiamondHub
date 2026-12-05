"""Holds wall screen sign-ins to their lease (``wallscreens.core``)."""
from channels.db import database_sync_to_async
from django.contrib.auth import logout
from django.contrib.auth.models import AnonymousUser

from . import core


class LeaseMiddleware:
    """After AuthenticationMiddleware: a wall screen's session whose lease has
    ended (checkout passed, signed out from Settings, screen removed) is signed
    out on its next request, before any view sees it."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session = getattr(request, "session", None)
        if session is not None and session.get(core.SESSION_DEVICE) and request.user.is_authenticated:
            if not core.lease_allows(session):
                # Past checkout before the tick: end the lease as the tick would, so
                # the screen is told (hub.wall_signout) and reloads to the guest view.
                core.end_expired_at_request(session)
                logout(request)
                request.user = AnonymousUser()
        return self.get_response(request)


class LeaseGuard:
    """ASGI, inside ``AuthMiddlewareStack``: a socket opened with a session
    whose lease has ended is anonymous."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "websocket" and scope.get("session") is not None:
            if not await database_sync_to_async(_allowed)(scope):
                scope = dict(scope, user=AnonymousUser())
        return await self.inner(scope, receive, send)


def _allowed(scope):
    user = scope.get("user")
    if user is None or not user.is_authenticated:
        return True
    return core.lease_allows(scope["session"])
