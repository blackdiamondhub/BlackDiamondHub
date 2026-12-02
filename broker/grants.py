"""What an app may ask the broker for.

Grants use the manifest permission grammar (``bdh_sdk.plugins.valid_permission``):
``ha.read:<entity glob>``, ``ha.call:<domain>.<service|*>``,
``events.publish:<topic pattern>``, ``events.subscribe:<topic pattern>``,
``alerts``, ``speakers``, ``media``, ``displays.read``, ``stays.read``, ``tools``,
``assistant.control``, ``notify.phone``, ``prefs.read``, ``appliances.report``, plus the admin-only ``ha.ws``.
"""
from fnmatch import fnmatchcase

from bdh_sdk import events

ALERTS = "alerts"
SPEAKERS = "speakers"
MEDIA = "media"
DISPLAYS_READ = "displays.read"
STAYS_READ = "stays.read"
TOOLS = "tools"
ASSISTANT_CONTROL = "assistant.control"
NOTIFY_PHONE = "notify.phone"
# A connector reports its appliances' values, events and signals (appliances/).
APPLIANCES_REPORT = "appliances.report"
# Household preferences, pushed into run_tool (hub_settings.prefs); never pulled.
PREFS_READ = "prefs.read"
HA_WS = "ha.ws"

# Topics only the hub publishes (the assistant's audit trail), whatever an
# app is granted or named.
HUB_TOPICS = frozenset({"assistant"})


def needs_ha(permissions):
    """Whether these permissions only work with Home Assistant set up
    (``ha.*``, and ``speakers``, which lists and plays through it)."""
    return any(p == SPEAKERS or p.startswith("ha.") for p in permissions or ())


def _with_prefix(grants, prefix):
    return [g[len(prefix):] for g in grants if g.startswith(prefix)]


def can_read(grants, entity_id):
    if not isinstance(entity_id, str) or not entity_id:
        return False
    return any(fnmatchcase(entity_id, glob) for glob in _with_prefix(grants, "ha.read:"))


def can_read_any(grants):
    return bool(_with_prefix(grants, "ha.read:"))


def can_call(grants, domain, service):
    if not isinstance(domain, str) or not isinstance(service, str):
        return False
    for grant in _with_prefix(grants, "ha.call:"):
        g_domain, _, g_service = grant.partition(".")
        if g_domain == domain and g_service in ("*", service):
            return True
    return False


def _own(app_id):
    return f"{app_id}/#"


def covers(granted, requested):
    """Whether topic pattern ``granted`` matches everything ``requested`` does."""
    try:
        want = events._segments(granted, wildcards=True)
        have = events._segments(requested, wildcards=True)
    except ValueError:
        return False
    for i, part in enumerate(want):
        if part == "#":
            return True
        if i >= len(have) or have[i] == "#":
            return False
        if part != "+" and (have[i] == "+" or part != have[i]):
            return False
    return len(want) == len(have)


def can_publish(grants, app_id, topic):
    try:
        parts = events._segments(topic, wildcards=False)
    except ValueError:
        return False
    if parts[0] in HUB_TOPICS:
        return False
    patterns = [_own(app_id), *_with_prefix(grants, "events.publish:")]
    return any(_safe_match(p, topic) for p in patterns)


def can_subscribe(grants, app_id, pattern):
    patterns = [_own(app_id), *_with_prefix(grants, "events.subscribe:")]
    return any(covers(p, pattern) for p in patterns)


def _safe_match(pattern, topic):
    try:
        return events.matches(pattern, topic)
    except ValueError:
        return False
