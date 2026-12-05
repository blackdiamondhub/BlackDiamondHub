"""The admin's Appliances page, and the Connectors section of hub settings."""
import logging
import re
import time
from datetime import datetime
from urllib.parse import urlencode

from django.db import transaction
import requests
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from bdh_sdk import appliances as ap
from broker.models import AppInstall
from hub_settings.views import _render, staff_page

from . import connector, howto, identity, outbox, rules, worker
from .models import FAILED, LIVE_STATES, OPEN, PENDING, Appliance, Delivery, Incident, Mapping

VERDICT_LABELS = {ap.GOOD: "Good", ap.CHECK: "Worth a look", ap.PROBLEM: "Problem", ap.CRITICAL: "Urgent",
                  ap.UNKNOWN: "Offline"}
# The icon (an <svg><symbol> id in the template) for each verdict and incident severity.
ICONS = {ap.GOOD: "good", ap.MAINTENANCE: "maint", ap.CHECK: "check", ap.PROBLEM: "warn", ap.CRITICAL: "error",
         ap.UNKNOWN: "unknown"}
HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,252})")


# -- the Appliances page --------------------------------------------------------------------------

def _age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min"
    if seconds < 36 * 3600:
        return f"{round(seconds / 3600)} h"
    return f"{round(seconds / 86400)} d"


def _qr(url):
    if not url:
        return ""
    try:
        from bdh_sdk.qr import qr_svg

        return qr_svg(url)
    except Exception:  # noqa: BLE001 - the QR is a nicety
        return ""


def _value_text(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.1f}".rstrip("0").rstrip(".")
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) or "none"
    return "—" if value is None else str(value)


def _event(e):
    at = e.get("at")
    text = ""
    if isinstance(at, (int, float)):
        dt = datetime.fromtimestamp(at, tz=outbox.site_tz())
        text = f"{dt:%b} {dt.day}, {dt:%H:%M}"
    data = e.get("data") if isinstance(e.get("data"), dict) else {}
    return {"kind": str(e.get("kind", "")).replace("_", " "), "at_text": text,
            "data": ", ".join(f"{k} {_value_text(v)}" for k, v in data.items())}


def _card(appliance, now):
    try:
        units = {s: d.unit for s, d in ap.get_type(appliance.type).sensors.items()}
    except ValueError:
        units = {}
    values = [{"sensor": v.sensor, "text": _value_text(v.value), "unit": units.get(v.sensor, "") if v.value is not None
               and not isinstance(v.value, (bool, list)) else "", "source": v.source,
               "age": _age((now - v.observed_at).total_seconds())} for v in appliance.values.all()]
    current = {v.sensor: v.value for v in appliance.values.all()}
    pct = current.get("hot_water_pct") if appliance.type.startswith("water_heater/") else None
    incidents = list(appliance.incidents.filter(state__in=LIVE_STATES).order_by("hidden", "-opened_at"))
    maintenance = [{"incident": i, "qr": _qr((i.howto or {}).get("url"))}
                   for i in incidents if i.severity == ap.MAINTENANCE and not i.hidden]
    alerts = [i for i in incidents if i.severity != ap.MAINTENANCE and not i.hidden]
    deliveries = list(Delivery.objects.filter(incident__appliance=appliance, status__in=[PENDING, FAILED])
                      .exclude(last_error="").order_by("-created")[:5])
    mapping = getattr(appliance, "mapping", None)
    # A critical alert keeps the "problem" verdict but shows as its own, louder level.
    level = appliance.verdict
    if level == ap.PROBLEM and any(i.severity == ap.CRITICAL for i in alerts):
        level = ap.CRITICAL
    for i in alerts:
        i.icon = ICONS.get(i.severity, "check")
    return {
        "appliance": appliance,
        "verdict": appliance.verdict,
        "level": level,
        "icon": ICONS.get(level, "unknown"),
        "verdict_label": ("Not set up" if level == ap.UNKNOWN and not (mapping and mapping.approved)
                          else VERDICT_LABELS.get(level, level)),
        "checked": rules.local_hhmm(appliance.verdict_at) if appliance.verdict_at else "",
        "pct": round(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None,
        "maintenance": maintenance,
        "alerts": alerts,
        "incidents": incidents,
        "values": values,
        "events": [_event(e) for e in (appliance.recent_events or [])[:10] if isinstance(e, dict)],
        "deliveries": deliveries,
        "mapping": mapping,
        "source": (mapping.source if mapping else "") or "",
        "error": mapping.last_error if mapping else "",
        "identity": identity.header(appliance),
    }


@staff_page
def appliances_page(request):
    now = timezone.now()
    appliances = Appliance.objects.select_related("install", "mapping").prefetch_related("values")
    return render(request, "appliances/appliances.html", {
        "cards": [_card(a, now) for a in appliances],
        "hub_alerts": list(Incident.objects.filter(appliance__isnull=True, family=rules.HISTORY,
                                                   state__in=LIVE_STATES).order_by("-opened_at")),
        "acked": request.GET.get("acked") == "1",
    })


def _howto_url(pk):
    url = ((get_object_or_404(Incident, pk=pk).howto or {}).get("url") or "")
    if not url:
        raise Http404("no how-to link")
    return url


@staff_page
def howto_info(request, pk):
    try:
        return JsonResponse(howto.info(_howto_url(pk)))
    except howto.HowtoError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    except requests.RequestException:
        return JsonResponse({"error": "couldn't fetch the guide"}, status=502)


@staff_page
def howto_page(request, pk, page):
    try:
        data = howto.page_png(_howto_url(pk), page)
    except (howto.HowtoError, requests.RequestException):
        raise Http404("page unavailable")
    response = HttpResponse(data, content_type="image/png")
    response["Cache-Control"] = "private, max-age=86400"
    return response


@staff_page
@require_POST
def acknowledge(request, pk):
    incident = get_object_or_404(Incident, pk=pk)
    if incident.state == OPEN:
        outbox.acknowledge(incident)
    return redirect(reverse("appliances") + "?acked=1")


# -- Settings → Connectors ---------------------------------------------------------------------------

def _connector_installs():
    return [i for i in AppInstall.objects.order_by("app_id")
            if isinstance(i.manifest, dict) and i.manifest.get("kind") == "connector"]


def _types(install):
    return [t for t in (install.manifest or {}).get("appliance_types") or () if isinstance(t, str)]


def _type_title(type_id):
    try:
        return ap.get_type(type_id).title
    except ValueError:
        return type_id


def _install_name(install):
    from broker.names import install_name

    return install_name(install)


def _status(appliance):
    mapping = getattr(appliance, "mapping", None)
    if mapping is None or not mapping.approved:
        return "Not mapped yet"
    return f"Mapped (version {mapping.version})"


@staff_page
def connectors(request, errors=None, form=None, status=200):
    rows = []
    for install in _connector_installs():
        types = _types(install)
        rows.append({
            "install": install, "name": _install_name(install), "types": [(t, _type_title(t)) for t in types],
            "appliances": [{"appliance": a, "status": _status(a), "type_title": _type_title(a.type),
                            "approved": bool(getattr(a, "mapping", None) and a.mapping.approved)}
                           for a in install.appliances.select_related("mapping")],
        })
    form = form or {}
    return _render(request, "appliances/connectors.html", "connectors", rows=rows,
                   errors_for=(errors or {}).get(form.get("app_id"), {}), form=form, created=request.GET.get("created", ""),
                   deleted=request.GET.get("deleted") == "1", removed=request.GET.get("removed", "")[:80],
                   remove_failed=request.GET.get("remove_failed") == "1",
                   status=status)


def _key_from(name):
    key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64].strip("-")
    return key


@staff_page
@require_POST
def appliance_new(request, app_id):
    install = get_object_or_404(AppInstall, app_id=app_id)
    if (install.manifest or {}).get("kind") != "connector":
        raise Http404("not a connector")
    name = request.POST.get("name", "").strip()
    key = request.POST.get("key", "").strip().lower() or _key_from(name)
    type_id = request.POST.get("type", "")
    errors = {}
    if not name:
        errors["name"] = "Give it a name."
    elif len(name) > 80:
        errors["name"] = "At most 80 characters."
    if not ap._KEY_RE.fullmatch(key or ""):
        errors["key"] = "Lowercase letters, digits, - and _, starting with a letter or digit."
    elif Appliance.objects.filter(key=key).exists():
        errors["key"] = "Another appliance has this id."
    if type_id not in _types(install):
        errors["type"] = "Pick a type this connector reads."
    if errors:
        return connectors(request, errors={app_id: errors},
                          form={"app_id": app_id, "name": name, "key": key, "type": type_id}, status=400)
    Appliance.objects.create(key=key, install=install, type=type_id, name=name)
    return redirect(reverse("appliances_mapping", args=[key]))


@staff_page
@require_POST
def appliance_delete(request, key):
    from . import remove

    appliance = get_object_or_404(Appliance, key=key)
    name = appliance.name
    try:
        remove.remove(appliance)
    except Exception:  # noqa: BLE001 - usually the history database being unreachable
        logging.getLogger(__name__).warning("couldn't remove appliance %s", key, exc_info=True)
        return redirect(reverse("appliances_connectors") + "?remove_failed=1")
    # The banner names what went ("Water heater removed.").
    return redirect(reverse("appliances_connectors") + "?" + urlencode({"removed": name}))


# -- the mapping page ---------------------------------------------------------------------------------

def _ha_slug(text):
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", (text or "").lower())).strip("_")


def shared_prefix(entities):
    """The ``_``-bounded prefix every entity's object id starts with (HA's node-name prefix), or ''."""
    ids = [e.partition(".")[2] for e in entities]
    if len(ids) < 2:
        return ""
    words = ids[0].split("_")
    for n in range(len(words) - 1, 0, -1):
        prefix = "_".join(words[:n])
        if all(i == prefix or i.startswith(prefix + "_") for i in ids):
            return prefix
    return ""


def esphome_object_id(entity_id, device, entities=(), role_id=""):
    """The ESPHome object id behind an HA entity: its object id without the device-name prefix.

    HA prefixes entity ids with the ESPHome node name, which isn't always the device's (renamed)
    name, so the prefix all of the device's entities share counts too. A nameless entity is just
    the prefix; the role id is the best guess for it.
    """
    object_id = entity_id.partition(".")[2]
    prefixes = [_ha_slug(device.get("name")), _ha_slug(device.get("name_by_user")), shared_prefix(entities)]
    for prefix in prefixes:
        if prefix and object_id.startswith(prefix + "_") and len(object_id) > len(prefix) + 1:
            return object_id[len(prefix) + 1:]
    if role_id and object_id in prefixes:
        return role_id
    return object_id


def match_roles(spec, entities):
    """``{role: entity_id}`` for each role with a matching entity (the shortest, i.e. most exact, id)."""
    bound = {}
    for role_id, role in spec.roles.items():
        hits = sorted((e for e in entities if role.matches(e)), key=len)
        if hits:
            bound[role_id] = hits[0]
    return bound


def candidate_devices(spec, registry):
    """HA devices with entities matching the spec's roles, best first: ``[(device, entity_ids, matches)]``."""
    by_device = {}
    for e in registry.get("entities") or ():
        if e.get("device_id") and not e.get("disabled_by"):
            by_device.setdefault(e["device_id"], []).append(e["entity_id"])
    out = []
    for device in registry.get("devices") or ():
        entities = sorted(by_device.get(device.get("id"), ()))
        n = len(match_roles(spec, entities))
        if n:
            out.append((device, entities, n))
    out.sort(key=lambda t: (-t[2], (t[0].get("name_by_user") or t[0].get("name") or "").lower()))
    return out


def _device_label(device):
    name = device.get("name_by_user") or device.get("name") or device.get("id")
    model = " ".join(x for x in (device.get("manufacturer"), device.get("model")) if x)
    return f"{name} ({model})" if model else name


def _registry(instance):
    from bdh_sdk import ha

    try:
        return ha.get_registry(instance=instance), ""
    except Exception as exc:  # noqa: BLE001 - HAError or a dead connection; shown on the page
        return {}, f"Couldn't read Home Assistant's devices: {type(exc).__name__}"


@staff_page
def details_page(request, key):
    """What the appliance is: reported, known by its connector, or entered here. Staff only."""
    appliance = get_object_or_404(Appliance.objects.select_related("install", "mapping"), key=key)
    if request.method == "POST":
        reset = [request.POST["reset"]] if request.POST.get("reset") in identity.NAMES else []
        posted = {} if reset else {n: request.POST[n] for n in identity.NAMES if n in request.POST}
        staff = identity.edit(appliance, posted, reset)
        if staff != (appliance.identity_staff or {}):
            Appliance.objects.filter(pk=appliance.pk).update(identity_staff=staff)
        return redirect(reverse("appliances_details", args=[appliance.key]) + "?saved=1")
    return _render(request, "appliances/details.html", "connectors", appliance=appliance,
                   fields=identity.fields(appliance), type_title=_type_title(appliance.type),
                   saved=request.GET.get("saved") == "1")


@staff_page
@sensitive_post_parameters("esphome_key")
def mapping_page(request, key):
    from hub_settings import ha as ha_settings
    from hub_settings import vault

    appliance = get_object_or_404(Appliance.objects.select_related("install"), key=key)
    mapping = getattr(appliance, "mapping", None) or Mapping(appliance=appliance)
    data = request.POST if request.method == "POST" else request.GET
    errors = {}

    spec, spec_error = None, ""
    try:
        spec = connector.mapping(appliance.install)
    except connector.ConnectorError as exc:
        spec_error = str(exc)

    instances = ha_settings.instances()
    instance = data.get("ha_instance") or mapping.ha_instance or ha_settings.default_id() or ""
    if instances and not any(i["id"] == instance for i in instances):
        instance = ha_settings.default_id()
    registry, registry_error = (_registry(instance) if instance and spec is not None else ({}, ""))
    devices = candidate_devices(spec, registry) if spec is not None else []
    device_id = data.get("ha_device") or mapping.ha_device or (devices[0][0]["id"] if devices else "")
    device_row = next((d for d in devices if d[0].get("id") == device_id), None)
    device, entities = (device_row[0], device_row[1]) if device_row else ({}, [])

    roles = []
    if spec is not None:
        auto = match_roles(spec, entities)
        same_device = device_id == mapping.ha_device
        for role_id, role in spec.roles.items():
            saved = (mapping.roles or {}).get(role_id, {}) if same_device else {}
            entity = data.get(f"role_{role_id}") if request.method == "POST" else None
            if entity is None:
                entity = saved.get("ha_entity") or auto.get(role_id, "")
            if entity and entity not in entities:
                entity = auto.get(role_id, "")
            object_id = (data.get(f"oid_{role_id}") or "").strip() if request.method == "POST" else ""
            if not object_id:
                object_id = (saved.get("esphome_object_id") if saved.get("ha_entity") == entity else "") or (
                    esphome_object_id(entity, device, entities, role_id) if entity else "")
            roles.append({"id": role_id, "role": role, "entity": entity, "object_id": object_id,
                          "options": [e for e in entities if e.split(".", 1)[0] == role.domain],
                          "auto": auto.get(role_id) == entity and bool(entity)})

    host = (data.get("esphome_host", mapping.esphome_host) or "").strip()
    try:
        port = int(data.get("esphome_port") or mapping.esphome_port or 6053)
    except ValueError:
        port, errors["esphome_port"] = mapping.esphome_port or 6053, "A port number, like 6053."
    secret = worker.secret_name(appliance.key)
    key_set = secret in vault.names(worker.VAULT_OWNER)

    if request.method == "POST":
        if spec is None:
            errors["spec"] = "The connector didn't answer, so the mapping can't be approved."
        if not device_row:
            errors["ha_device"] = "Pick the device."
        missing = [r["id"] for r in roles if r["role"].required and not r["entity"]]
        if missing:
            errors["roles"] = "Every required role needs an entity: " + ", ".join(missing) + "."
        bad_oid = [r["id"] for r in roles if r["entity"] and not ap._MATCH_RE.fullmatch(r["object_id"] or "")]
        if bad_oid:
            errors["roles"] = (errors.get("roles", "") + " ESPHome ids look wrong for: " + ", ".join(bad_oid)
                               + ".").strip()
        if host and not HOST_RE.fullmatch(host):
            errors["esphome_host"] = "A host name or IP address, like 192.168.10.28."
        if not 0 < port < 65536:
            errors["esphome_port"] = "A port number, like 6053."
        new_key = data.get("esphome_key", "")
        if new_key and not vault.available():
            errors["esphome_key"] = "The secret store has no key on this hub, so a key can't be saved."
        if not errors:
            with transaction.atomic():
                if data.get("clear_key"):
                    vault.delete_secret(worker.VAULT_OWNER, secret)
                    key_set = False
                elif new_key:
                    vault.set_secret(worker.VAULT_OWNER, secret, new_key.strip(), user=request.user)
                    key_set = True
                mapping.esphome_host, mapping.esphome_port = host, port
                mapping.esphome_key_secret = secret if key_set else ""
                mapping.ha_instance, mapping.ha_device = instance or "", device_id
                mapping.roles = {r["id"]: {"ha_entity": r["entity"], "esphome_object_id": r["object_id"]}
                                 for r in roles if r["entity"]}
                mapping.spec = spec.to_dict()
                mapping.version += 1
                mapping.approved_at, mapping.approved_by = timezone.now(), request.user
                mapping.source, mapping.alive_at, mapping.source_down_since = "", None, None
                mapping.role_seen, mapping.last_error, mapping.device_info = {}, "", {}
                mapping.save()
            transaction.on_commit(worker.nudge)
            return redirect(reverse("appliances_mapping", args=[appliance.key]) + "?approved=1")

    return _render(request, "appliances/mapping.html", "connectors",
                   appliance=appliance, mapping=mapping, spec=spec, spec_error=spec_error,
                   instances=instances, instance=instance, registry_error=registry_error,
                   devices=[{"id": d.get("id"), "label": _device_label(d), "matches": n} for d, _e, n in devices],
                   device_id=device_id, roles=roles, host=host, port=port, key_set=key_set,
                   vault_ok=vault.available(), errors=errors, approved=request.GET.get("approved") == "1",
                   type_title=_type_title(appliance.type), status=400 if errors else 200,
                   now=time.time())
