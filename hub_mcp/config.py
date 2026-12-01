"""MCP's hub settings (``AppSetting`` rows of the ``hub`` app) and the listener heartbeat."""
from datetime import timedelta

from django.utils import timezone

HUB_APP = "hub"
ENABLED = "mcp_enabled"
LOG_APPS = "mcp_log_apps"
DEFAULT_LOG_APPS = ("voice", "sentinel")
HEARTBEAT = "mcp_heartbeat"
HEARTBEAT_EVERY = 60
HEARTBEAT_STALE = timedelta(minutes=3)


def _get(key, default):
    from hub_settings.models import AppSetting

    row = AppSetting.objects.filter(app_id=HUB_APP, key=key).first()
    return default if row is None else row.value


def _set(key, value, user=None):
    from hub_settings.models import AppSetting

    AppSetting.objects.update_or_create(app_id=HUB_APP, key=key, defaults={"value": value, "updated_by": user})


def enabled():
    return _get(ENABLED, False) is True


def set_enabled(value, user=None):
    _set(ENABLED, bool(value), user)


def log_apps():
    value = _get(LOG_APPS, None)
    if not isinstance(value, list):
        return list(DEFAULT_LOG_APPS)
    return [v for v in value if isinstance(v, str) and v != "hub"]


def set_log_apps(apps, user=None):
    _set(LOG_APPS, sorted({a for a in apps if isinstance(a, str) and a and a != "hub"}), user)


def beat(now=None):
    from hub_settings.models import AppState

    AppState.objects.update_or_create(app_id=HUB_APP, key=HEARTBEAT,
                                      defaults={"value": (now or timezone.now()).isoformat()})


def last_beat():
    from datetime import datetime

    from hub_settings.models import AppState

    row = AppState.objects.filter(app_id=HUB_APP, key=HEARTBEAT).first()
    if row is None or not isinstance(row.value, str):
        return None
    try:
        return datetime.fromisoformat(row.value)
    except ValueError:
        return None


def listener_running(now=None):
    seen = last_beat()
    return seen is not None and (now or timezone.now()) - seen < HEARTBEAT_STALE
