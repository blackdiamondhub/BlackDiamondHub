"""Keeps the broker on its own port, whatever server runs the hub.

``broker.proxy.PortDispatcher`` already does this under daphne; this covers
``runserver`` and tests. On the broker port only ``/_broker/rpc/<op>`` is
served (and ``GET /_broker/level``, the hub's level for the supervisor's
live check, no token, nothing secret), straight from here, so the hub's other middleware (sessions, CSRF,
``ALLOWED_HOSTS`` — apps call in by the bridge IP) never sees broker calls.
Everywhere else ``/_broker`` doesn't exist.
"""
import re

from django.http import HttpResponseNotFound, JsonResponse

from . import conf

RPC_PATH = re.compile(r"^/_broker/rpc/(?P<op>[a-z_]+\.[a-z_]+)$")
LEVEL_PATH = "/_broker/level"


def level(request):
    """The hub's level (catalog.HUB_LEVEL): what the supervisor compares an
    app's ``min_hub`` with before every start. An older hub has no such
    route (404), which the supervisor reads as level 0."""
    if request.method not in ("GET", "HEAD"):
        return JsonResponse({"error": "GET only"}, status=405)
    from .catalog import HUB_LEVEL

    body = {"hub_level": HUB_LEVEL}
    try:
        from .ha_policy import accepts_legacy

        # Whether a version asking for unlimited HA access may run (the
        # supervisor checks before its own rollback restores one). Left out
        # when the hub can't tell: the supervisor then treats it as no.
        body["legacy_ha"] = bool(accepts_legacy())
    except Exception:
        pass
    resp = JsonResponse(body)
    resp["Cache-Control"] = "no-store"
    return resp


class BrokerPortMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        if path in ("/mcp", "/mcp/"):  # only daphne-mcp serves MCP (hub_mcp.asgi)
            return HttpResponseNotFound("Not found")
        if str(request.META.get("SERVER_PORT")) == str(conf.broker_port()):
            if path == LEVEL_PATH:
                return level(request)
            match = RPC_PATH.match(path)
            if match is None:
                return HttpResponseNotFound("Not found")
            from .views import rpc

            return rpc(request, match["op"])
        if path == "/_broker" or path.startswith("/_broker/"):
            return HttpResponseNotFound("Not found")
        return self.get_response(request)
