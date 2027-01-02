"""The broker's ops: what a container app may ask the hub to do for it.

Each op takes the calling :class:`~broker.models.AppInstall`, its effective
grants and the JSON payload, checks the grants and calls the hub's own
in-process SDK functions. Ops raise :class:`OpError` to refuse.
"""
import base64
import binascii
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone as dt_timezone

from bdh_sdk import events as bus
from bdh_sdk.plugins import stay_is_admin
from django.conf import settings
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_variables

from . import grants as g

log = logging.getLogger(__name__)

MAX_BODY = 256 * 1024
MAX_UPLOAD_BODY = 8 * 1024 * 1024
MAX_SUBSCRIPTIONS = 32

# Ops worth an audit entry even when allowed (they change something).
AUDITED = frozenset({
    "ha.call_service", "ha.upload_media", "speakers.announce", "speakers.play",
    "alerts.push", "alerts.dismiss", "state.set", "state.delete", "events.subscribe",
    "secrets.get", "secrets.get_record", "secrets.set", "secrets.delete",
    "shares.missing", "shares.put_blob", "shares.publish", "shares.list", "shares.open",
    "tools.open", "tools.call", "tools.close", "assistant.set", "notify.phone",
    "appliances.signal", "appliances.command", "lifecycle.hold", "lifecycle.release", "lifecycle.wake_at",
    "lifecycle.cancel_wake", "network_routes.set",
})

# Ops whose audit entry records only the secret's name, never the payload.
SECRET_OPS = frozenset({"secrets.get", "secrets.get_record", "secrets.set", "secrets.delete"})


class OpError(Exception):
    STATUS = {"forbidden": 403, "invalid": 400, "unknown_op": 404, "not_found": 404,
              "rate_limited": 429, "too_large": 413, "bad_ticket": 403, "not_admitted": 403, "bad_session": 400, "ha_error": 500,
              "announce_error": 500, "unavailable": 503, "versioned": 409, "error": 500,
              # network_routes.set: refused before anything reached UniFi (a 5xx would read as "may be sent").
              "authority_changed": 409, "config_changed": 409, "busy": 409, "route_invalid": 409,
              "stopped": 409, "not_configured": 409, "unifi_error": 409}

    def __init__(self, code, message, reason=None, entity_name=None):
        super().__init__(message)
        self.code = code
        self.status = self.STATUS.get(code, 500)
        # A scoped Home Assistant refusal: why (bdh_sdk.ha_scope.REASONS) and
        # the friendly name of the entity it's about.
        self.reason = reason
        self.entity_name = entity_name


def forbidden(message):
    return OpError("forbidden", message)


def invalid(message):
    return OpError("invalid", message)


def _str(payload, key, required=True):
    value = payload.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value):
        raise invalid(f"{key} must be a string")
    return value


def _own(install, payload):
    """The payload's ``app``, which must be the caller's own id."""
    app = payload.get("app")
    if app != install.app_id:
        raise forbidden(f"{install.app_id} may not touch {app!r}'s data")
    return app


def _require(grants, grant):
    if grant not in grants:
        raise forbidden(f"needs the {grant!r} permission")


def _instance(payload):
    """The payload's Home Assistant ``instance`` id, or ``None`` for the default."""
    from hub_settings import ha as instances

    value = payload.get("instance")
    if value is None:
        return None
    if not isinstance(value, str) or not instances.exists(value):
        raise invalid(f"unknown Home Assistant instance {value!r}")
    return value


def _ha_call(fn, *args, instance=None):
    from bdh_sdk import ha

    try:
        return fn(*args, instance=instance)
    except ha.HAError as exc:
        raise OpError("ha_error", str(exc)) from None


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def _when(value, key):
    if value is None:
        return None
    when = parse_datetime(value) if isinstance(value, str) else None
    if when is None or when.tzinfo is None:
        raise invalid(f"{key} must be an ISO time with a timezone")
    return when


def _jsonable_history(history):
    out = {}
    for eid, points in (history or {}).items():
        out[eid] = [[t.isoformat() if isinstance(t, datetime) else t, v] for t, v in points]
    return out


# --- settings / state ---------------------------------------------------------

#: Hub-wide settings every app may read (bdh_sdk.location / bdh_sdk.units).
PUBLIC_HUB_SETTINGS = frozenset({"location", "units"})


def settings_get(install, grants, payload):
    from hub_settings import store

    if payload.get("app") == "hub" and payload.get("key") in PUBLIC_HUB_SETTINGS:
        app = "hub"
    else:
        app = _own(install, payload)
    key = _str(payload, "key")
    try:
        return {"found": True, "value": store.lookup(app, key)}
    except KeyError:
        pass
    # Then the site's [apps.<app>] table, as in-process apps get it.
    site_apps = getattr(settings, "HUB_SITE_APPS", {}) or {}
    if key in site_apps.get(app, {}):
        return {"found": True, "value": site_apps[app][key]}
    return {"found": False, "value": None}


def _state():
    from hub_settings.state import DatabaseStateBackend

    return DatabaseStateBackend()


@contextmanager
def _while_installed(install):
    """A write of the app's own data, in one transaction holding its install row (the row lock an
    uninstall takes first: ``bindings.lock_identity``). Refused once the install is gone, so a write
    authenticated before a purged uninstall can't put its data back after it."""
    from django.db import transaction

    from .models import AppInstall

    with transaction.atomic():
        if not list(AppInstall.objects.select_for_update().filter(pk=install.pk).values_list("pk", flat=True)):
            raise OpError("not_found", f"{install.app_id} isn't installed")
        yield


def state_get(install, grants, payload):
    app = _own(install, payload)
    try:
        return {"found": True, "value": _state().get(app, _str(payload, "key"))}
    except KeyError:
        return {"found": False, "value": None}


def state_set(install, grants, payload):
    app = _own(install, payload)
    key = _str(payload, "key")
    with _while_installed(install):
        _state().set(app, key, payload.get("value"))
    return None


def state_delete(install, grants, payload):
    app = _own(install, payload)
    _state().delete(app, _str(payload, "key"))
    return None


def state_keys(install, grants, payload):
    return list(_state().keys(_own(install, payload)))


# --- secrets -------------------------------------------------------------------
# The app is always the caller's own (from its token); a payload "app" is ignored.
# Errors never include the value.

def _secret_name(payload):
    from bdh_sdk.secrets import check_name

    try:
        return check_name(payload.get("name"))
    except ValueError:
        raise invalid("name must be 1-64 of a-z 0-9 _") from None


def _vault(fn, *args):
    from hub_settings.vault import SecretStoreError

    try:
        return fn(*args)
    except SecretStoreError:
        raise OpError("error", "secret store unavailable") from None


@sensitive_variables()
def secrets_get(install, grants, payload):
    from hub_settings import vault

    name = _secret_name(payload)
    try:
        return {"found": True, "value": _vault(vault.get_secret, install.app_id, name)}
    except KeyError:
        return {"found": False, "value": None}


@sensitive_variables()
def secrets_get_record(install, grants, payload):
    """The secret with its ``rev`` and the app's current ``cred_rev`` (read-only; plan §1.4). Its
    existence is how an app knows this hub fences writes, before it writes anything. The value and
    ``cred_rev`` are read under the install-row lock the writers hold (Settings saves, fenced
    ``secrets.set``), so they always come from the same committed credentials."""
    from hub_settings import account, vault

    name = _secret_name(payload)
    with _while_installed(install):
        try:
            value, rev = _vault(vault.get_record, install.app_id, name)
            found = True
        except KeyError:
            value, rev, found = None, None, False
        cred = account.install_cred_rev(install)
    return {"found": found, "value": value, "rev": rev, "fenced": True, "cred_rev": cred}


def _fence_args(payload):
    rev, cred_rev = payload.get("rev"), payload.get("cred_rev")
    if rev is not None and (isinstance(rev, bool) or not isinstance(rev, int) or rev < 1):
        raise invalid("rev must be a positive integer")
    if cred_rev is not None and not isinstance(cred_rev, str):
        raise invalid("cred_rev must be a string")
    return rev, cred_rev


@sensitive_variables()
def secrets_set(install, grants, payload):
    """Without ``rev``/``cred_rev`` as always (the row becomes unversioned). With them the write is
    fenced, decided inside the install-row transaction against what committed before it (plan §1.4):
    a ``cred_rev`` that no longer matches writes nothing; then a missing, unversioned or lower stored
    ``rev`` is written, the same ``rev`` and value is ``same``, anything else ``conflict``."""
    import hmac

    from bdh_sdk.secrets import check_value
    from hub_settings import account, vault

    name = _secret_name(payload)
    value = payload.get("value")
    try:
        check_value(value)
    except (TypeError, ValueError) as exc:
        raise invalid(str(exc)) from None
    rev, cred_rev = _fence_args(payload)
    if rev is None and cred_rev is None:
        with _while_installed(install):
            _vault(vault.set_secret, install.app_id, name, value)
        return None
    with _while_installed(install):
        if cred_rev is not None and cred_rev != account.install_cred_rev(install):
            return {"result": "cred_changed"}
        try:
            stored_value, stored = _vault(lambda: vault.get_record(install.app_id, name, lock=True))
        except KeyError:
            stored_value, stored = None, None
        if rev is None or stored is None or stored < rev:
            _vault(lambda: vault.set_secret(install.app_id, name, value, rev=rev))
            return {"result": "written", "rev": rev}
        if stored == rev and hmac.compare_digest(stored_value.encode(), value.encode()):
            return {"result": "same", "rev": rev}
        return {"result": "conflict", "rev": stored}


def secrets_delete(install, grants, payload):
    from hub_settings import vault

    try:
        vault.delete_secret(install.app_id, _secret_name(payload))
    except vault.Versioned:
        raise OpError("versioned", "a versioned secret can't be deleted") from None
    return None


# --- alerts -------------------------------------------------------------------

def alerts_push(install, grants, payload):
    from bdh_sdk import alerts

    from .paths import app_url

    _require(grants, g.ALERTS)
    _own(install, payload)
    fields = {k: payload[k] for k in ("app", "key", "title", "embed_url", "body", "ttl", "wake",
                                      "sound", "speak", "resound", "admins_only", "message", "tone")
              if k in payload}
    if fields.get("message"):
        # A text-only alert: the hub draws it (alerts.js, textContent only), so
        # there is no app page to show and an embed_url as well is refused.
        if fields.get("embed_url"):
            raise invalid("an alert has either embed_url or message, not both")
        fields.pop("embed_url", None)
    else:
        # The app's paths are on its own origin: show them through the hub, and
        # only ever its own pages (never a hub page or another app's).
        fields["embed_url"] = app_url(install.app_id, fields.get("embed_url"), "/_bare")
        if not fields["embed_url"]:
            raise invalid("embed_url must be a path within the app")
    _silence_if_allowlisted(install, grants, fields)
    sound = fields.get("sound")
    if isinstance(sound, str) and sound.startswith("/"):
        fields["sound"] = app_url(install.app_id, sound, "/_raw")
        if not fields["sound"]:
            raise invalid("sound must be a chime name or a path within the app")
    try:
        alert = alerts.Alert(**fields)
    except (TypeError, ValueError) as exc:
        raise invalid(str(exc)) from None
    alerts.push(alert)
    return None


def _silence_if_allowlisted(install, grants, fields):
    """An app offered wall screens although it holds ``alerts`` (inventory.SCREEN_SPEAKER_APPS) must not
    also make a screen speak through an alert, or an announcement could play twice (#597): its alerts lose
    ``speak`` and ``resound``, and an app ``sound`` path (which could carry speech) falls back to the hub's
    default chime. A built-in chime name is kept. ``install`` is the authenticated caller (``_own``)."""
    from hub_settings.speakers import inventory

    if install.app_id not in inventory.SCREEN_SPEAKER_APPS or g.ALERTS not in grants:
        return
    dropped = [k for k in ("speak", "resound") if fields.pop(k, None) is not None]
    sound = fields.get("sound")
    if isinstance(sound, str) and sound.startswith("/"):
        del fields["sound"]
        dropped.append("sound")
    if dropped:
        log.info("alerts: %s may speak on wall screens; its alert's %s silenced", install.app_id,
                 ", ".join(dropped))


def alerts_dismiss(install, grants, payload):
    from bdh_sdk import alerts

    _require(grants, g.ALERTS)
    app = _own(install, payload)
    try:
        alerts.dismiss(app, _str(payload, "key"))
    except ValueError as exc:
        raise invalid(str(exc)) from None
    return None


# --- phone notifications --------------------------------------------------------

def notify_phone(install, grants, payload):
    """Push a notification to the admin's phone through ntfy (``notify.phone``)."""
    from bdh_sdk import notify

    from hub_settings import phone

    from . import names
    from .paths import app_url

    _require(grants, g.NOTIFY_PHONE)
    try:
        note = notify.check(payload.get("title"), payload.get("message"), payload.get("key"),
                            payload.get("priority", "default"), payload.get("click"))
    except ValueError as exc:
        raise invalid(str(exc)) from None
    click = None
    if note["click"] is not None:
        click = app_url(install.app_id, note["click"])
        if not click:
            raise invalid("click must be a path within the app")
    delivered, reason = phone.send(install.app_id, names.install_name(install), note, click)
    return {"delivered": delivered, "reason": reason}


# --- appliances (connectors) ----------------------------------------------------

def _appliance(install, grants, payload):
    """The appliance ``payload["key"]`` names, which ``install`` must be the connector of now, with the
    ticket the write is fenced by (``appliances.bindings``). Anything else is ``not_found``: an
    appliance with no connector, another connector's, or a live image the hub hasn't verified."""
    from bdh_sdk import appliances as ap

    from appliances import bindings
    from appliances.models import Appliance

    _require(grants, g.APPLIANCES_REPORT)
    if not getattr(install, "auth", None):
        # Only a request the broker authenticated (views.rpc: tokens.authenticate) may write: its token
        # is checked again under the binding's lock at the commit (apply._lock).
        raise forbidden("appliance writes need an authenticated app token")
    key = payload.get("key")
    try:
        ap._name("appliance key", key, ap._KEY_RE)
    except ValueError as exc:
        raise invalid(str(exc)) from None
    # One snapshot: this install's active binding of the key, with the mapping version and the image
    # it is pinned to, is the ticket the write is checked against under the appliance's row lock
    # (apply._lock); capture also asks the supervisor (not its cached view) that this image runs now.
    held = bindings.capture(install, key)
    if held is None:
        raise OpError("not_found", f"no appliance {key!r} for this app")
    appliance = Appliance.objects.filter(pk=held.appliance).first()
    if appliance is None:
        raise OpError("not_found", f"no appliance {key!r} for this app")
    return appliance, held


def _apply(install, appliance, ticket, decoded, source, evidence=None):
    from appliances import apply

    try:
        # The token this request was signed with, re-checked under the binding's lock at the commit: a
        # token retired (or rotated away) while the request was in flight writes nothing.
        apply.apply(appliance, decoded, source=source, ticket=ticket, auth=install.auth, evidence=evidence)
    except apply.Stale:
        raise OpError("not_found", f"no appliance {appliance.key!r} for this app") from None


def _observed_at(payload):
    from bdh_sdk import appliances as ap

    value = payload.get("observed_at")
    if value is None:
        return None
    try:
        return ap._time("observed_at", value)
    except ValueError as exc:
        raise invalid(str(exc)) from None


def _sample_time(payload):
    """§13.3: when this report's values were sampled. A 0.67 envelope declares ``report_sample_time`` and
    carries ``sampled_at`` (the vendor read time); without it the report is no evidence (None). An older
    connector's report has no sample time: it counts from the hub's receipt time, or from its own
    ``observed_at`` when that is earlier. ``observed_at`` may be when a cached value was packaged, so it is
    never a reason to count a report as later than it arrived, but a value it says is older than the permit
    can't be the write's."""
    from bdh_sdk import appliances as ap

    if payload.get("report_sample_time"):
        value = payload.get("sampled_at")
        if value is None:
            return None
        try:
            ts = ap._time("sampled_at", value)
        except ValueError as exc:
            raise invalid(str(exc)) from None
        return datetime.fromtimestamp(ts, tz=dt_timezone.utc)
    received = time.time()
    claimed = _observed_at(payload)
    return datetime.fromtimestamp(received if claimed is None else min(received, claimed), tz=dt_timezone.utc)


def appliances_report(install, grants, payload):
    """A connector's current values for one of its appliances."""
    from bdh_sdk import appliances as ap

    from appliances import registry

    appliance, ticket = _appliance(install, grants, payload)
    values = payload.get("values")
    try:
        # Against the contract it is bound with (base plus its extension's sensors, as admitted).
        registry.check_values(values, appliance)
    except ValueError as exc:
        raise invalid(str(exc)) from None
    observed_at = _observed_at(payload)
    source = payload.get("source")
    if source is None:
        source = "connector"
    else:
        try:
            ap.check_source(source)  # a vendor connection the connector holds itself (design §5.2)
        except ValueError as exc:
            raise invalid(str(exc)) from None
    # S16.3 / §13.3: a report may be evidence for an open execute command (one it names, or a class-A
    # command whose frozen sensor it carries). Stored and reconciled in the same transaction and under the
    # same lock and token re-check as its values; anything not eligible is ordinary data only.
    from appliances.control import execute_path

    at = _sample_time(payload)

    def evidence(locked, held):
        execute_path.store_evidence(locked, held, install, payload, values, at)
    _apply(install, appliance, ticket, ap.Decoded(values=values, observed_at=observed_at), source, evidence)
    return {"accepted": True}


def appliances_event(install, grants, payload):
    from bdh_sdk import appliances as ap

    appliance, ticket = _appliance(install, grants, payload)
    try:
        event = ap.Event.from_dict({k: v for k, v in payload.items() if k != "key"})
    except (TypeError, ValueError) as exc:
        raise invalid(str(exc)) from None
    _apply(install, appliance, ticket, ap.Decoded(events=(event,)), "connector")
    return {"accepted": True}


def appliances_signal(install, grants, payload):
    from bdh_sdk import appliances as ap

    appliance, ticket = _appliance(install, grants, payload)
    try:
        signal = ap.Signal.from_dict(payload.get("signal"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise invalid(str(exc)) from None
    _apply(install, appliance, ticket, ap.Decoded(signals=(signal,)), "connector")
    return {"accepted": True}


# --- events -------------------------------------------------------------------

def events_publish(install, grants, payload):
    from . import events_bridge

    topic = _str(payload, "topic")
    if topic.startswith("_"):
        raise forbidden(f"topics starting with _ are the hub's own: {topic!r}")
    if "wake" in payload:
        # Wakes are the hub's own (M8 plan §2.10, broker/wake.py); an app can't ask one for others.
        raise invalid("wake is set by the hub only")
    if not g.can_publish(grants, install.app_id, topic):
        raise forbidden(f"may not publish {topic!r}")
    events_bridge.publish(install.app_id, topic, payload.get("data"))
    return None


def events_subscribe(install, grants, payload):
    from . import events_bridge

    patterns = payload.get("patterns")
    if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
        raise invalid("patterns must be a list of strings")
    patterns = sorted(set(patterns))
    if len(patterns) > MAX_SUBSCRIPTIONS:
        raise invalid(f"at most {MAX_SUBSCRIPTIONS} patterns")
    for pattern in patterns:
        try:
            bus._segments(pattern, wildcards=True)
        except ValueError as exc:
            raise invalid(str(exc)) from None
    # The hub's own topics (``_shares/...``) reach an app directly when it
    # should get them, so they need no grant and aren't bus subscriptions.
    patterns = [p for p in patterns if not p.startswith("_")]
    refused = [p for p in patterns if not g.can_subscribe(grants, install.app_id, p)]
    if refused:
        raise forbidden(f"may not subscribe to {', '.join(refused)}")
    events_bridge.subscribe(install.app_id, patterns)
    return None


# --- shares ---------------------------------------------------------------------

def _shares_call(fn, *args):
    from . import shares

    try:
        return fn(*args)
    except shares.ShareError as exc:
        raise OpError(exc.code, str(exc)) from None


def shares_missing(install, grants, payload):
    from . import shares

    return {"missing": _shares_call(shares.missing, install.app_id, payload.get("sha256"))}


def shares_put_blob(install, grants, payload):
    from . import shares

    mime = _str(payload, "mime")
    try:
        data = base64.b64decode(_str(payload, "data_b64").encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        raise invalid("data_b64 must be base64") from None
    return {"sha256": _shares_call(shares.put_blob, install.app_id, mime, data)}


def shares_publish(install, grants, payload):
    from . import shares

    revision = _shares_call(shares.publish, install, payload.get("name"), payload.get("main"),
                            payload.get("attachments"), payload.get("expected_revision"))
    return {"revision": revision}


def shares_list(install, grants, payload):
    from . import shares

    from . import contracts

    out = shares.list_for(install)
    for share in out:
        share["updated"] = share["updated"].isoformat() if share["updated"] else None
    # The contracts the caller may read, so it can tell "off" from "no provider yet".
    return {"shares": out, "reads": sorted(contracts.readable(install))}


def shares_open(install, grants, payload):
    from . import shares

    return _shares_call(shares.open_share, install, payload.get("provider"), payload.get("name"),
                        payload.get("if_revision"), payload.get("if_rev"))


# --- Home Assistant -----------------------------------------------------------

def ha_get_entity_state(install, grants, payload):
    from bdh_sdk import ha

    eid = _str(payload, "entity_id")
    if not g.can_read(grants, eid):
        raise forbidden(f"may not read {eid}")
    return _ha_call(ha.get_entity_state, eid, instance=_instance(payload))


def _entity_ids(payload):
    ids = payload.get("entity_ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise invalid("entity_ids must be a list of strings")
    return ids


def _readable(grants, ids):
    refused = [i for i in ids if not g.can_read(grants, i)]
    if refused:
        raise forbidden(f"may not read {', '.join(refused[:5])}")
    return ids


def ha_get_entity_states(install, grants, payload):
    from bdh_sdk import ha

    ids = _readable(grants, _entity_ids(payload))
    return _ha_call(ha.get_entity_states, ids, instance=_instance(payload)) or {}


def ha_get_history(install, grants, payload):
    from bdh_sdk import ha

    ids = _readable(grants, _entity_ids(payload))
    start = _when(payload.get("start"), "start")
    if start is None:
        raise invalid("start is required")
    end = _when(payload.get("end"), "end")
    return _jsonable_history(_ha_call(ha.get_history, ids, start, end, instance=_instance(payload)))


def _scope_error(exc, instance=None, install=None):
    """A refused Home Assistant call as a typed ``forbidden`` OpError, with
    the friendly name of the entity it's about when HA has one and the app
    may read or control it (never a name it couldn't learn otherwise)."""
    name = None
    entity = getattr(exc, "entity", None)
    from bdh_sdk import ha_scope

    from . import ha_policy

    if (install is not None and instance is not None and isinstance(entity, str)
            and ha_scope._ENTITY_RE.fullmatch(entity)):  # never a malformed id
        try:
            if ha_policy.controls(install, entity, instance, getattr(install, "auth_generation", None),
                                  running=not getattr(install, "running_unconfirmed", False)):
                name = _friendly(entity, instance)
        except Exception:
            name = None
    return OpError("forbidden", str(exc), reason=exc.reason, entity_name=name)


def _friendly(entity_id, instance):
    from bdh_sdk import ha

    try:
        st = ha.get_entity_state(entity_id, instance=instance)
    except Exception:
        return entity_id
    attrs = st.get("attributes") if isinstance(st, dict) else None
    name = attrs.get("friendly_name") if isinstance(attrs, dict) else None
    return name if isinstance(name, str) and name else entity_id


def _resolved_instance(payload):
    from . import ha_policy

    try:
        return ha_policy.resolve_instance(payload.get("instance"))
    except ValueError as exc:
        raise invalid(str(exc)) from None


def _default_only(payload):
    """Media ops reach only the hub's default instance."""
    from bdh_sdk.ha_scope import ScopeError

    from . import ha_policy

    instance = _resolved_instance(payload)
    if instance != ha_policy.default_instance():
        raise _scope_error(ScopeError("not_reviewed", "this op works only on the hub's own "
                                      "Home Assistant"))
    return instance


def ha_call_service(install, grants, payload):
    """Call a Home Assistant service, within the app's ``ha.call`` grants.

    A scoped grant (``ha.call:<d>.<s>@<target>``) is always enforced: only
    the reviewed payload (bdh_sdk.ha_scope) is sent. A call only a legacy
    grant names runs exactly as before while the hub's mode is ``log``/``off``
    (``log`` records what the policy would say), and is refused in
    ``enforce`` or once legacy grants are no longer accepted."""
    from . import ha_policy

    domain, service = _str(payload, "domain"), _str(payload, "service")
    instance = _resolved_instance(payload)
    # Durable before anything is attempted, cleared once its count is stored:
    # a write whose count is lost (a crash in between) is a gap for the gate.
    marker = ha_policy.begin(install)
    try:
        return _call_service(install, payload, domain, service, instance, marker)
    finally:
        ha_policy.finish(marker)  # no count was due (refused as invalid, or HA failed)


def _call_service(install, payload, domain, service, instance, marker):
    from bdh_sdk import ha
    from bdh_sdk.ha_scope import ScopeError

    from . import ha_policy

    extra = payload.get("extra_data")
    entity_id = payload.get("entity_id")
    path = payload.get("path") if isinstance(payload.get("path"), str) else None
    generation = getattr(install, "auth_generation", None)
    # Read after the marker is durable and never while set_mode() is between
    # its gate check and its store (see write_policy).
    mode, legacy_ok = ha_policy.write_policy()
    try:
        # What really runs first: a swap settles on the new container's own
        # token, and a version the supervisor rolled back to loses its writes.
        from . import services

        install = services.ha_access_now(install, generation)
        if getattr(install, "running_unverified", False):
            # Another build of the approved version runs and the hub can't
            # verify it yet: its grants are kept, but no write of any kind
            # (legacy included) until it can (#584).
            raise ScopeError("not_ready", f"{install.app_id}: the hub can't verify the build that runs yet; "
                             "Home Assistant writes wait until it can")
        how, checked = ha_policy.decide(install, domain, service, entity_id, extra, instance,
                                        generation=generation)
        if how != "legacy" and getattr(install, "running_unconfirmed", False):
            # Scoped access is bound to the version the supervisor confirms
            # runs; a legacy grant (refused under enforce below) is not.
            raise ScopeError("not_ready", f"{install.app_id}: the hub can't confirm which version runs; "
                             "Home Assistant writes wait until it can")
    except ScopeError as exc:
        _note_scoped(install, instance, domain, service, exc, path, marker)
        raise _scope_error(exc, instance, install) from None
    if how == "legacy":
        if mode == "enforce" or not legacy_ok:
            exc = ScopeError("legacy_grant", f"{install.app_id}'s permission to call {domain}.{service} "
                             "isn't limited to chosen devices, and this hub now requires that")
            _note_scoped(install, instance, domain, service, exc, path, marker)
            raise _scope_error(exc) from None
        # Today's path, unchanged: the same checks, payload and dispatch.
        if extra is not None and not isinstance(extra, dict):
            raise invalid("extra_data must be an object")
        if entity_id is not None and not isinstance(entity_id, (str, list)):
            raise invalid("entity_id must be a string or a list")
        inst = None if payload.get("instance") is None else instance
        ok, err = _ha_call(ha.call_service, domain, service, entity_id, extra, instance=inst)
        if mode == "log":
            _shadow(install, instance, domain, service, entity_id, extra, path, ok=bool(ok), marker=marker)
        return [bool(ok), err]
    ok, err = _ha_call(ha.post_service, domain, service, checked.body, instance=instance)
    ha_policy.record(install, kind="scoped", instance=instance, domain=domain,
                     service=service, targets=(*checked.targets, *checked.extra_targets),
                     path=path, ok=bool(ok), marker=marker)
    return [bool(ok), err]


def _note_scoped(install, instance, domain, service, exc, path, marker=None):
    from . import ha_policy

    ha_policy.record(install, kind="scoped", instance=instance, domain=str(domain),
                     service=str(service), targets=(exc.entity,) if exc.entity else (),
                     would_refuse=True, reason=exc.reason, path=path, ok=False, marker=marker)


def _shadow(install, instance, domain, service, entity_id, extra, path, ok=None, marker=None):
    """Record what the policy would have said about a call run under a
    legacy grant. Never raises; never touches the call."""
    from . import ha_policy

    try:
        refuse, reason, targets = ha_policy.shadow(install, domain, service, entity_id, extra, instance)
    except Exception:
        ha_policy.log.exception("HA shadow check for %s failed", install.app_id)
        ha_policy.record(install, kind="legacy", instance=instance, domain=domain,
                         service=service, would_refuse=True, reason="legacy_grant",
                         eval_error=True, path=path, ok=ok, marker=marker)
        return
    # Until the admin saves, every legacy call is a would-be refusal
    # (legacy_grant); whether the pending scoped list would fit it is the
    # separate migration decision.
    ha_policy.record(install, kind="legacy", instance=instance, domain=domain,
                     service=service, targets=targets, would_refuse=True,
                     reason=reason or "legacy_grant", path=path, migration=refuse, ok=ok,
                     marker=marker)


def ha_targets(install, grants, payload):
    """``ha.targets``: what this app may aim ``domain.service`` at, with
    friendly names. ``None`` for a call only a legacy grant names."""
    from bdh_sdk import ha

    from . import ha_policy, services

    domain, service = _str(payload, "domain"), _str(payload, "service")
    instance = _resolved_instance(payload)
    # The same fence as a write: the token's own generation, and the build
    # the supervisor runs checked against the one the access is bound to.
    generation = getattr(install, "auth_generation", None)
    install = services.ha_access_now(install, generation)
    ids = ha_policy.allowed_targets(install, domain, service, instance, generation=generation,
                                    running=not getattr(install, "running_unconfirmed", False))
    if ids is None:
        return None
    states = {}
    real = [i for i in ids if not i.startswith("notify.")]
    if real:
        try:
            states = ha.get_entity_states(real, instance=instance) or {}
        except ha.HAError:
            states = {}
    out = []
    for eid in ids:
        st = states.get(eid) if isinstance(states, dict) else None
        attrs = st.get("attributes") if isinstance(st, dict) else None
        name = attrs.get("friendly_name") if isinstance(attrs, dict) else None
        out.append({"entity_id": eid, "name": name if isinstance(name, str) and name else eid})
    return out


# Uploads land under the app's own folder, from the authenticated install.
MEDIA_NAMESPACE = "bdh/apps/"
_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
MEDIA_EXTENSIONS = frozenset({"mp3", "wav", "ogg", "m4a", "jpg", "png", "webp", "json", "txt"})
MAX_MEDIA_FOLDERS = 2


def _segment(value, what):
    if not _SEGMENT_RE.fullmatch(value) or value in (".", ".."):
        raise invalid(f"bad {what} {value!r}")
    return value


def media_folder(install, folder, filename):
    """``bdh/apps/<app_id>[/a[/b]]`` and the checked filename, or raises."""
    import posixpath

    parts = [p for p in (folder or "").strip("/").split("/") if p] if folder else []
    if len(parts) > MAX_MEDIA_FOLDERS:
        raise invalid(f"folder may have at most {MAX_MEDIA_FOLDERS} levels")
    for p in parts:
        _segment(p, "folder")
    _segment(filename, "filename")
    if "." not in filename or filename.rsplit(".", 1)[1].lower() not in MEDIA_EXTENSIONS:
        raise invalid("filename must end in " + ", ".join(sorted(MEDIA_EXTENSIONS)))
    root = MEDIA_NAMESPACE + install.app_id
    full = posixpath.normpath("/".join([root, *parts]))
    if full != root and not full.startswith(root + "/"):
        raise invalid("folder must stay inside the app's own media folder")
    return full, filename


def ha_upload_media(install, grants, payload):
    from bdh_sdk import ha

    _require(grants, g.MEDIA)
    try:
        data = base64.b64decode(_str(payload, "data").encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        raise invalid("data must be base64") from None
    instance = _default_only(payload)
    folder, filename = media_folder(install, _str(payload, "folder", required=False),
                                    _str(payload, "filename"))
    return _ha_call(ha.upload_media, folder, filename, data, _str(payload, "content_type"),
                    instance=instance)


_TTS_ENGINE_RE = re.compile(r"tts\.[a-z0-9_]{1,64}")
_VOICE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def ha_get_tts(install, grants, payload):
    """Speech audio for a short message: only a ``tts.*`` engine Home
    Assistant has, a message of at most MAX_TTS_TEXT characters, and no
    options but a ``voice`` name."""
    from bdh_sdk import ha
    from bdh_sdk.alerts import MAX_TTS_TEXT

    _require(grants, g.MEDIA)
    engine = _str(payload, "engine_id")
    if not _TTS_ENGINE_RE.fullmatch(engine):
        raise invalid("engine_id must be a tts.* entity")
    message = _str(payload, "message").strip()
    if not message or len(message) > MAX_TTS_TEXT:
        raise invalid(f"message must be 1 to {MAX_TTS_TEXT} characters")
    options = payload.get("options")
    if options in (None, {}):
        options = None
    elif not (isinstance(options, dict) and set(options) == {"voice"}
              and isinstance(options["voice"], str) and _VOICE_RE.fullmatch(options["voice"])):
        raise invalid("options may only name a voice")
    instance = _default_only(payload)
    try:
        known = isinstance(ha.get_entity_state(engine, instance=instance), dict)
    except Exception:
        known = False
    if not known:
        raise invalid(f"{engine} isn't a TTS engine in Home Assistant")
    # bdh_sdk.ha.get_tts fetches only the TTS file HA returned for this
    # request, on HA's own origin, without following redirects.
    audio, ctype = _ha_call(ha.get_tts, engine, message, options, instance=instance)
    return {"audio": _b64(audio), "content_type": ctype}


def ha_get_all_states(install, grants, payload):
    from bdh_sdk import ha

    if not g.can_read_any(grants):
        raise forbidden("needs an ha.read permission")
    states = _ha_call(ha.get_all_states, instance=_instance(payload)) or []
    return [s for s in states if isinstance(s, dict) and g.can_read(grants, s.get("entity_id"))]


def ha_registry(install, grants, payload):
    """The entity/device registries, limited to entities the app may read."""
    from bdh_sdk import ha

    if not g.can_read_any(grants):
        raise forbidden("needs an ha.read permission")
    platform = _str(payload, "platform", required=False)
    reg = _ha_call(lambda instance: ha.get_registry(platform=platform, instance=instance),
                   instance=_instance(payload)) or {}
    entities = [e for e in reg.get("entities") or () if isinstance(e, dict)
                and (platform is None or e.get("platform") == platform)
                and g.can_read(grants, e.get("entity_id"))]
    device_ids = {e.get("device_id") for e in entities if e.get("device_id")}
    devices = [d for d in reg.get("devices") or () if isinstance(d, dict) and d.get("id") in device_ids]
    area_ids = {x.get("area_id") for x in (*entities, *devices) if x.get("area_id")}
    areas = [a for a in reg.get("areas") or () if isinstance(a, dict) and a.get("area_id") in area_ids]
    return {"entities": entities, "devices": devices, "areas": areas,
            "unit_system": reg.get("unit_system") or {}}


def ha_instances(install, grants, payload):
    from hub_settings import ha as instances

    if not g.can_read_any(grants):
        raise forbidden("needs an ha.read permission")
    return instances.instances()


_PROXY_RE = re.compile(r"/api/(?:media_player_proxy|image_proxy)/([a-z0-9_]+\.[a-z0-9_]+)")


def static_allowed(install, grants, path):
    """Whether ``ha.get_static`` may fetch ``path``: a speaker's or camera's
    picture (the app must be able to read that entity). Nothing else: no TTS
    cache, no media files (get_static sends no token, and HA serves those
    only with one, so allowing them would be surface with no use)."""
    import posixpath
    from urllib.parse import unquote

    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return False
    route = unquote(path.split("?", 1)[0])
    if "\\" in route or any(s in (".", "..") for s in route.split("/")):
        return False
    if posixpath.normpath(route) != route:
        return False
    m = _PROXY_RE.fullmatch(route)
    return bool(m) and g.can_read(grants, m.group(1))


def ha_get_static(install, grants, payload):
    from bdh_sdk import ha
    from bdh_sdk.ha_scope import ScopeError

    _require(grants, g.MEDIA)
    path = _str(payload, "path")
    instance = _default_only(payload)
    if not static_allowed(install, grants, path):
        raise _scope_error(ScopeError("not_reviewed", f"{path.split('?', 1)[0]} isn't a file apps may fetch"))
    # bdh_sdk.ha.get_static checks the final URL stays on HA and doesn't
    # follow redirects.
    return _b64(_ha_call(ha.get_static, path, instance=instance))


# --- speakers -----------------------------------------------------------------

def _speakers_call(fn, *args, **kwargs):
    from bdh_sdk import ha, speakers

    try:
        return fn(*args, **kwargs)
    except speakers.AnnounceError as exc:
        raise OpError("announce_error", str(exc)) from None
    except ha.HAError as exc:
        raise OpError("ha_error", str(exc)) from None
    except ValueError as exc:
        raise invalid(str(exc)) from None


def _as_caller(install, fn, *args, **kwargs):
    """``_speakers_call`` with the hub's speaker layer told which app is asking: it offers wall screens
    only to apps that can't make a screen speak through an alert (inventory.screens_allowed, #597)."""
    from hub_settings.speakers import inventory

    token = inventory.caller.set(install)
    try:
        return _speakers_call(fn, *args, **kwargs)
    finally:
        inventory.caller.reset(token)


def speakers_list(install, grants, payload):
    from bdh_sdk import speakers

    _require(grants, g.SPEAKERS)
    return [list(pair) for pair in _as_caller(install, speakers.list_speakers) or ()]


def speakers_devices(install, grants, payload):
    from bdh_sdk import speakers

    _require(grants, g.SPEAKERS)
    return _as_caller(install, speakers.devices) or []


def _tts_kwargs(payload):
    kwargs = {"voice": _str(payload, "voice", required=False)}
    if payload.get("tts_engine") is not None:
        kwargs["tts_engine"] = _str(payload, "tts_engine")
    return kwargs


def _speaker_ids(payload):
    ids = payload.get("speakers")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise invalid("speakers must be a list of strings")
    return ids


def _volume(payload):
    volume = payload.get("volume")
    if volume is not None and (isinstance(volume, bool) or not isinstance(volume, (int, float))):
        raise invalid("volume must be a number")
    return volume


def speakers_announce(install, grants, payload):
    from bdh_sdk import speakers

    _require(grants, g.SPEAKERS)
    ids, volume = _speaker_ids(payload), _volume(payload)
    detail = payload.get("detail") is True
    kwargs = _tts_kwargs(payload)
    if detail:
        kwargs["detail"] = True
    respect = payload.get("respect_quiet_hours", False)
    if not isinstance(respect, bool):
        raise invalid("respect_quiet_hours must be true or false")
    if respect:
        kwargs["respect_quiet_hours"] = True
    try:
        message = speakers.check_message(_str(payload, "message"))
    except ValueError as exc:
        raise invalid(str(exc)) from None
    result = _as_caller(install, speakers.announce, message, ids, volume,
                            _str(payload, "chime", required=False), **kwargs)
    if detail:
        return dict(result or {})
    if respect and result == speakers.QUIET:
        return speakers.QUIET
    return list(result or ())


def speakers_play(install, grants, payload):
    from bdh_sdk import speakers

    _require(grants, g.SPEAKERS)
    ids, volume = _speaker_ids(payload), _volume(payload)
    try:
        audio = base64.b64decode(_str(payload, "audio").encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        raise invalid("audio must be base64") from None
    if len(audio) > speakers.MAX_PLAY_BYTES:
        raise OpError("too_large", "audio must be at most 2 MB")
    detail = payload.get("detail") is True
    result = _as_caller(install, speakers.play, audio, ids, volume, night=payload.get("night") is True, detail=detail)
    if detail:
        return dict(result or {})
    return list(result or ())


def speakers_tts(install, grants, payload):
    from bdh_sdk import speakers

    _require(grants, g.SPEAKERS)
    audio, ctype = _speakers_call(speakers.tts_audio, _str(payload, "message"), **_tts_kwargs(payload))
    return {"audio": _b64(audio), "content_type": ctype}


# --- hub ------------------------------------------------------------------------

def hub_brand(install, grants, payload):
    """The hub's name and subtitle. (Not the monogram file paths: they mean
    nothing inside an app's container and aren't JSON.) The SDK's startup
    announce reads it, so it must always answer."""
    from bdh_sdk import branding

    brand = branding.brand()
    return {"name": str(brand.get("name") or ""), "subtitle": str(brand.get("subtitle") or "")}


def hub_quiet_hours(install, grants, payload):
    """The hub's quiet hours now (bdh_sdk.quiet_hours, SDK 0.68+). Needs no permission: it is the same
    night window every wall screen shows."""
    from hub import quiet_hours

    return quiet_hours.status()


def displays_status(install, grants, payload):
    """Last heartbeat per client IP, and each wall screen's newest signed render
    sample (keyed by screen id, never joined by IP). Only IPs, times and the
    v1 render fields: no paths or user agents."""
    from django.utils import timezone

    from display.apps import DisplayConfig
    from display.models import Heartbeat
    from wallscreens import render
    from wallscreens.models import WallScreen

    _require(grants, g.DISPLAYS_READ)
    now = timezone.now()
    ready = DisplayConfig.ready_since or now
    newest = render.latest()

    def sample(row):
        if row is None:
            return None
        return {"observed_at": row.observed_at.isoformat(), "received_at": row.received_at.isoformat(),
                "eligible": row.eligible, "data": {k: row.data.get(k) for k in render.SCHEMA}}

    return {
        "ready_since": ready.isoformat(),
        "now": now.isoformat(),
        "clients": [
            {"ip": ip, "last_seen": seen.isoformat(),
             "age_seconds": max(0, int((now - seen).total_seconds()))}
            for ip, seen in Heartbeat.objects.order_by("ip").values_list("ip", "last_seen")
        ],
        "screens": [
            {"id": public_id, "name": name, "render": sample(newest.get(pk))}
            for pk, public_id, name in WallScreen.objects.order_by("name", "id").values_list("pk", "public_id", "name")
        ],
    }


def stays_current(install, grants, payload):
    """The stay in progress (cached, last-good, never past checkout), or None."""
    from hub import modes, status

    _require(grants, g.STAYS_READ)
    stay = status.current_stay()
    if not stay:
        return {"stay": None}
    admin = stay_is_admin(stay)

    def iso(t):
        return t.isoformat() if t else None
    return {"stay": {"guest": stay["guest"], "arrival": iso(stay["arrival"]),
                     "checkout": iso(stay["checkout"]), "admin": admin, "key": modes.stay_key(stay)}}


def _assistant_state(state):
    return {"enabled": state["enabled"], "changed_at": state["changed_at"],
            "source": state["source"], "reason": state["reason"]}


def assistant_status(install, grants, payload):
    """Whether the voice assistant is switched on (any app may ask)."""
    from hub_settings import assistant_switch

    return _assistant_state(assistant_switch.state())


def assistant_set(install, grants, payload):
    """Switch the voice assistant on or off (``assistant.control``)."""
    from hub_settings import assistant_switch

    _require(grants, g.ASSISTANT_CONTROL)
    enabled, reason = payload.get("enabled"), payload.get("reason", "")
    if not isinstance(enabled, bool):
        raise invalid("enabled must be true or false")
    if not isinstance(reason, str):
        raise invalid("reason must be a string")
    return _assistant_state(assistant_switch.set_enabled(
        enabled, f"app:{install.app_id}", reason=reason[:assistant_switch.MAX_REASON]))


def _session(install, payload):
    from hub import tools

    try:
        return tools.load_session(payload.get("token"), install.app_id)
    except tools.BadSession as exc:
        raise OpError(tools.BAD_SESSION, str(exc)) from None


def tools_open(install, grants, payload):
    """Start an assistant session; the hub picks its mode (see ``hub.tools``)."""
    from hub import tools

    _require(grants, g.TOOLS)
    kind = payload.get("kind", tools.VOICE)
    if kind not in tools.KINDS:
        raise invalid(f"unknown session kind {kind!r}")
    display = _str(payload, "display", required=False)
    screen = _str(payload, "screen", required=False)
    return tools.open_session(install.app_id, kind, display, screen)


def tools_list(install, grants, payload):
    from hub import tools

    _require(grants, g.TOOLS)
    session = _session(install, payload)
    mode = tools.session_mode(session)
    try:
        tools.check_session(session, mode)
    except tools.BadSession as exc:
        raise OpError(tools.BAD_SESSION, str(exc)) from None
    return {"tools": tools.listing(mode, session=session)}


def tools_call(install, grants, payload):
    from hub import tools

    _require(grants, g.TOOLS)
    session = _session(install, payload)
    try:
        return tools.call(session, payload.get("name"), payload.get("args"))
    except tools.BadSession as exc:
        # The session had preferences and may not any more: the caller starts over.
        raise OpError(tools.BAD_SESSION, str(exc)) from None


def tools_close(install, grants, payload):
    """End an assistant session (the conversation is over); closing twice is fine."""
    from hub import tools

    _require(grants, g.TOOLS)
    try:
        session = tools.load_session(payload.get("token"), install.app_id)
    except tools.BadSession as exc:
        if str(exc) == "session ended":
            return {"closed": True}
        raise OpError(tools.BAD_SESSION, str(exc)) from None
    tools.close_session(session)
    return {"closed": True}


# --- lifecycle ----------------------------------------------------------------
# An on-demand app keeps itself awake with a hold ("until T") and asks to be
# started at a time with a wake. It can only ever name its own: the app id is
# the caller's.

# The key goes into the supervisor's URL path, so it is checked here too.
LIFECYCLE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
LIFECYCLE_REASON_MAX = 120


def _lifecycle_key(payload):
    key = _str(payload, "key")
    if not LIFECYCLE_KEY_RE.fullmatch(key):
        raise invalid("key must be 1-64 letters, digits or _.:- and start with a letter or digit")
    return key


def _lifecycle_reason(payload):
    reason = payload.get("reason", "")
    if not isinstance(reason, str):
        raise invalid("reason must be a string")
    return reason[:LIFECYCLE_REASON_MAX]


def _lifecycle(install, fn, *args):
    """Call the supervisor for the caller's own app; returns its live holds and wakes."""
    from . import supervisor

    if not install.is_container or not supervisor.enabled():
        return {"supervised": False, "holds": {}, "wakes": {}}
    try:
        view = fn(install.app_id, *args)
    except supervisor.Invalid as exc:
        raise invalid(exc.detail) from None
    except supervisor.Conflict as exc:
        raise invalid(exc.detail) from None
    except supervisor.NotFound:
        raise OpError("not_found", f"{install.app_id} isn't installed on the supervisor") from None
    except supervisor.SupervisorError as exc:
        raise OpError("unavailable", str(exc)) from None
    return {"supervised": True, "holds": view.get("holds") or {}, "wakes": view.get("wakes") or {}}


def _timestamp(payload, key):
    when = _when(payload.get(key), key)
    if when is None:
        raise invalid(f"{key} must be an ISO time with a timezone")
    return when.timestamp()


def lifecycle_hold(install, grants, payload):
    """Stay awake until ``until`` (renew to go past 24 h); a past time ends the hold."""
    from . import supervisor

    return _lifecycle(install, supervisor.hold, _lifecycle_key(payload), _timestamp(payload, "until"),
                      _lifecycle_reason(payload))


def status_refresh(install, grants, payload):
    """Ask the hub to re-read this app's tile status (M8 plan §2.10): its cached lines are dropped and
    show "Checking..." until the next pull answers. No grant: it touches only the app's own tile.
    Rate-limited to one per 10 s (``ratelimit.SLOW``)."""
    from hub import status

    status.invalidate([install.app_id], "app")
    return None


def lifecycle_release(install, grants, payload):
    from . import supervisor

    return _lifecycle(install, supervisor.release, _lifecycle_key(payload))


def lifecycle_wake_at(install, grants, payload):
    """Be started at ``at`` if asleep then (at most 30 days ahead)."""
    from . import supervisor

    return _lifecycle(install, supervisor.wake_at, _lifecycle_key(payload), _timestamp(payload, "at"),
                      _lifecycle_reason(payload))


def lifecycle_cancel_wake(install, grants, payload):
    from . import supervisor

    return _lifecycle(install, supervisor.cancel_wake, _lifecycle_key(payload))


def _consumer(name):
    """A consumer appliance op (seam S6): ``appliances.control.consumer.<name>(install, payload)``. What the
    caller may see is decided there, per appliance, from its grants and its own binding (plan §6)."""
    def op(install, grants, payload):
        from appliances.control import consumer

        return getattr(consumer, name)(install, payload)

    op.__name__ = op.__qualname__ = f"appliances_{name}"
    return op


def _connector_op(name):
    """A connector op of seam S4 (M5): ``appliances.connector_ops.<name>(install, grants, payload)``."""
    def op(install, grants, payload):
        from appliances import connector_ops

        return getattr(connector_ops, name)(install, grants, payload)

    op.__name__ = op.__qualname__ = f"appliances_{name}"
    return op


def network_routes_status(install, grants, payload):
    """A hub-managed network route's TVs and states (``netroutes``); grant ``unifi.route:<route>``."""
    from netroutes import ops as nr

    return nr.status(install, grants, payload)


def network_routes_set(install, grants, payload):
    """Turn one TV of a route on or off with an admin's action ticket (``netroutes.ops.set_route``)."""
    from netroutes import ops as nr

    return nr.set_route(install, grants, payload)


OPS = {
    "settings.get": settings_get,
    "state.get": state_get,
    "state.set": state_set,
    "state.delete": state_delete,
    "state.keys": state_keys,
    "secrets.get": secrets_get,
    "secrets.get_record": secrets_get_record,
    "secrets.set": secrets_set,
    "secrets.delete": secrets_delete,
    "alerts.push": alerts_push,
    "alerts.dismiss": alerts_dismiss,
    "events.publish": events_publish,
    "events.subscribe": events_subscribe,
    "ha.get_entity_state": ha_get_entity_state,
    "ha.get_entity_states": ha_get_entity_states,
    "ha.get_history": ha_get_history,
    "ha.call_service": ha_call_service,
    "ha.upload_media": ha_upload_media,
    "ha.get_tts": ha_get_tts,
    "ha.get_all_states": ha_get_all_states,
    "ha.get_static": ha_get_static,
    "ha.targets": ha_targets,
    "ha.instances": ha_instances,
    "ha.registry": ha_registry,
    "speakers.list": speakers_list,
    "speakers.devices": speakers_devices,
    "speakers.announce": speakers_announce,
    "speakers.play": speakers_play,
    "speakers.tts": speakers_tts,
    "hub.brand": hub_brand,
    "hub.quiet_hours": hub_quiet_hours,
    "displays.status": displays_status,
    "stays.current": stays_current,
    "assistant.status": assistant_status,
    "assistant.set": assistant_set,
    "notify.phone": notify_phone,
    "appliances.report": appliances_report,
    "appliances.event": appliances_event,
    "appliances.signal": appliances_signal,
    "appliances.state": _consumer("state"),
    "appliances.view": _consumer("view"),
    "appliances.history": _consumer("history"),
    "appliances.authorize": _consumer("authorize"),
    "appliances.own_open_commands": _consumer("own_open_commands"),
    "appliances.next_allowed": _consumer("next_allowed"),
    "appliances.open_commands": _consumer("open_commands"),
    "appliances.command_status": _consumer("command_status"),
    "appliances.command": _consumer("command"),
    "appliances.register": _connector_op("register"),
    "appliances.mine": _connector_op("mine"),
    "appliances.describe": _connector_op("describe"),
    "appliances.preflight": _connector_op("preflight"),
    "shares.missing": shares_missing,
    "shares.put_blob": shares_put_blob,
    "shares.publish": shares_publish,
    "shares.list": shares_list,
    "shares.open": shares_open,
    "tools.open": tools_open,
    "tools.list": tools_list,
    "tools.call": tools_call,
    "tools.close": tools_close,
    "lifecycle.hold": lifecycle_hold,
    "lifecycle.release": lifecycle_release,
    "lifecycle.wake_at": lifecycle_wake_at,
    "lifecycle.cancel_wake": lifecycle_cancel_wake,
    "status.refresh": status_refresh,
    "network_routes.status": network_routes_status,
    "network_routes.set": network_routes_set,
}

# Every op that reaches Home Assistant, and how (tests check this covers OPS).
#   read:   reads states/registry/history, gated by ha.read globs
#   write:  changes HA state, gated by scoped ha.call grants (ha_policy)
#   media:  default instance only; upload_media writes only the app's own
#           folder, get_static reads only allow-listed paths, get_tts makes
#           HA render speech and returns only that file
#   speaker: plays through HA media players (speakers grant; per-app speaker
#           limits are a follow-up)
OP_CLASS = {
    "ha.get_entity_state": "read", "ha.get_entity_states": "read", "ha.get_history": "read",
    "ha.get_all_states": "read", "ha.registry": "read", "ha.instances": "read",
    "ha.targets": "read",
    "ha.call_service": "write",
    "ha.upload_media": "media", "ha.get_tts": "media", "ha.get_static": "media",
    "speakers.list": "speaker", "speakers.devices": "speaker", "speakers.announce": "speaker",
    "speakers.play": "speaker", "speakers.tts": "speaker",
}

UPLOAD_OPS = frozenset({"ha.upload_media", "shares.put_blob", "speakers.play"})


def max_body(op):
    return MAX_UPLOAD_BODY if op in UPLOAD_OPS else MAX_BODY
