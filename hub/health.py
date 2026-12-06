"""Liveness/readiness endpoint used by the Docker HEALTHCHECK and CI."""
from django.db import connection
from django.http import JsonResponse

HEALTH_PATH = '/healthz'


class HealthCheckMiddleware:
    """Answer ``/healthz`` before any other middleware.

    It runs ahead of CommonMiddleware so probes from inside the container
    (Host: 127.0.0.1) are not rejected by ALLOWED_HOSTS.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path != HEALTH_PATH:
            return self.get_response(request)
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT 1')
        except Exception as exc:  # noqa: BLE001 - any DB failure means unhealthy
            return JsonResponse({'status': 'error', 'db': str(exc)[:200]}, status=503)
        body = {'status': 'ok'}
        history = _history()
        if history is not None:
            body['history'] = history
        body['device_writes'] = _device_writes()
        return JsonResponse(body)


def _device_writes():
    """The device write gate: ``"off"`` or ``"on (<n> hosts)"`` (never which hosts)."""
    try:
        from appliances.control import gate
        return gate.describe()
    except Exception:  # noqa: BLE001 - never fail a health probe on it
        return 'off'


def _history():
    """The appliance-history buffer (rows waiting, rows dropped over its cap since the hub started), when
    history is on in this process; None otherwise."""
    try:
        from appliance_history import store
    except Exception:  # noqa: BLE001 - never fail a health probe on it
        return None
    if not store.enabled():
        return None
    s = store.status()
    return {'buffered': s['buffered'], 'dropped': s['dropped'], 'down': s['down_since'] is not None}
