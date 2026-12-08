"""The Home Assistant instances ``bdh_sdk.ha`` talks to, from Settings → Home Assistant.

Only saved instances exist; with none saved, Home Assistant isn't set up.
Tokens are vault secrets of the ``hub`` app.
"""

import re
import threading

from django.views.decorators.debug import sensitive_variables

VAULT_OWNER = "hub"
DEFAULT_ID = "ha"
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")

_lock = threading.Lock()
_cache = None
_tokens = {}


def token_name(instance_id):
    return f"ha_token_{instance_id}"


def clear(**_kwargs):
    global _cache
    with _lock:
        _cache = None
        _tokens.clear()


def _rows():
    global _cache
    with _lock:
        if _cache is None:
            from .models import HAInstance

            _cache = list(HAInstance.objects.order_by("order", "name"))
        return _cache


def instances():
    """``[{id, name, site, default}]`` with exactly one default."""
    rows = _rows()
    if not rows:
        return []
    default = next((r.id for r in rows if r.is_default), rows[0].id)
    return [{"id": r.id, "name": r.name, "site": r.site, "default": r.id == default} for r in rows]


def default_id():
    return next((i["id"] for i in instances() if i["default"]), None)


def exists(instance_id):
    return any(i["id"] == instance_id for i in instances())


@sensitive_variables()
def connection(instance=None):
    """``(url, token)`` for ``instance`` (``None`` is the default)."""
    from bdh_sdk.ha import HAError

    rows = _rows()
    if not rows:
        from hub import navpath

        raise HAError(f"Home Assistant isn't set up ({navpath.settings('Home Assistant')})")
    if instance is None:
        instance = default_id()
    row = next((r for r in rows if r.id == instance), None)
    if row is None:
        raise HAError(f"unknown Home Assistant instance {instance!r}")
    return row.url, _token(row.id)


@sensitive_variables()
def _token(instance_id):
    with _lock:
        if instance_id in _tokens:
            return _tokens[instance_id]
    from . import vault

    try:
        token = vault.get_secret(VAULT_OWNER, token_name(instance_id))
    except KeyError:
        token = ""
    with _lock:
        _tokens[instance_id] = token
    return token


class HubProvider:
    """The ``bdh_sdk.ha`` provider (``ha.set_provider``)."""

    def instances(self):
        return instances()

    def connection(self, instance=None):
        return connection(instance)
